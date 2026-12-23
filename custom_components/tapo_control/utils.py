import asyncio
import datetime
import filecmp
import hashlib
from ipaddress import ip_address
import pathlib
import re
import onvif
import os
import shutil
import socket
import tempfile
import time
import urllib.parse
import uuid
import requests
import base64
from typing import Callable, Optional

from functools import partial
from contextlib import aclosing
from bisect import bisect_left
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.core import HomeAssistant
from homeassistant.config_entries import ConfigEntry
from pytapo.media_stream.downloader import Downloader
from pytapo.media_stream.snapshot import getRecordingSnapshots
from homeassistant.components.media_source.error import Unresolvable

from haffmpeg.tools import IMAGE_JPEG, ImageFrame
from aiohttp import ClientError
from onvif.exceptions import ONVIFError
from pytapo import Tapo
from zeep.exceptions import Fault, TransportError
from homeassistant.helpers.network import NoURLAvailableError, get_url

from homeassistant.helpers.entity import DeviceInfo
from homeassistant.components.ffmpeg import DATA_FFMPEG

from homeassistant.const import (
    CONF_IP_ADDRESS,
    CONF_USERNAME,
    CONF_PASSWORD,
    CONF_HOST,
)
from homeassistant.util import slugify, dt as dt_util

from .const import (
    BRAND,
    CONF_TRANSPORT_METHOD,
    CONTROL_PORT,
    DOMAIN_CONFIG,
    ENABLE_MEDIA_SYNC,
    DOMAIN,
    CONF_ONVIF_TRANSPORT,
    ONVIF_TRANSPORT_AUTO,
    ONVIF_TRANSPORT_PULLPOINT,
    ONVIF_TRANSPORT_WEBHOOKS,
    HOT_DIR_DELETE_TIME,
    LOGGER,
    CLOUD_PASSWORD,
    CUSTOM_STREAM_OPTIONS,
    CONF_RTSP_TRANSPORT,
    MEDIA_SYNC_COLD_STORAGE_PATH,
    MEDIA_SYNC_HOURS,
    MEDIA_THUMBNAIL_CACHE,
    MEDIA_THUMBNAIL_PRELOAD,
    THUMBNAIL_CACHE_SECONDS,
    TIME_SYNC_DST,
    TIME_SYNC_NDST,
    TPLINK_DOMAIN,
    SIGNAL_ONVIF_EVENTS,
    UPDATE_INTERVAL_BATTERY,
    UPDATE_INTERVAL_BATTERY_DEFAULT,
)
from .onvif_events import TapoEventManager, TapoOnvifCamera

UUID = uuid.uuid4().hex
ALARM_CONFIG_TYPES = ("getAlarm", "getAlarmConfig", "getAlertConfig")


def isBatteryPowered(camData):
    basicInfo = camData.get("basic_info", {})
    return any(
        basicInfo.get(field) in ("BATTERY", "SOLAR")
        for field in ("power", "power_mode")
    )


def _is_used_by_tplink(hass: HomeAssistant, host: str) -> bool:
    for entry in hass.config_entries.async_entries(
        TPLINK_DOMAIN, include_ignore=False, include_disabled=False
    ):
        if entry.data.get(CONF_HOST) != host:
            continue
        return True
    return False


def _onvif_webhook_url_error(hass) -> str | None:
    """Check the same Home Assistant URL that Core gives to the camera."""
    try:
        url = urllib.parse.urlsplit(get_url(hass, prefer_external=False))
    except (NoURLAvailableError, ValueError):
        return "webhook_url_unavailable"
    if url.scheme != "http":
        return "webhook_requires_http"
    host = (url.hostname or "").rstrip(".").lower()
    if not host:
        return "webhook_url_unavailable"
    if host == "localhost" or host.endswith(".localhost"):
        return "webhook_url_not_reachable_from_camera"
    try:
        address = ip_address(host)
    except ValueError:
        return None
    if address.is_loopback or address.is_unspecified:
        return "webhook_url_not_reachable_from_camera"
    return None


def mark_entry_data_for_refresh(hass: HomeAssistant, entry: dict) -> None:
    config_entry = entry.get("entry")
    root_entry = (
        hass.data.get(DOMAIN, {}).get(config_entry.entry_id) if config_entry else None
    )
    if root_entry is None:
        root_entry = entry

    root_entry["lastUpdate"] = 0
    for child in root_entry.get("childDevices", []):
        child["lastUpdate"] = 0


async def async_force_entry_refresh(hass: HomeAssistant, entry: dict) -> None:
    mark_entry_data_for_refresh(hass, entry)
    await entry["coordinator"].async_request_refresh()


def get_custom_stream_source(entry, stream):
    return entry.data.get(CUSTOM_STREAM_OPTIONS.get(stream), "")


def get_custom_stream_links(data):
    return {key: data.get(key, "") for key in CUSTOM_STREAM_OPTIONS.values()}


def getStreamSource(entry, stream):
    if custom_source := get_custom_stream_source(entry, stream):
        return custom_source
    username = entry.data.get(CONF_USERNAME)
    password = entry.data.get(CONF_PASSWORD)
    host = entry.data.get(CONF_IP_ADDRESS)
    username = urllib.parse.quote_plus(username)
    password = urllib.parse.quote_plus(password)
    streamURL = f"rtsp://{username}:{password}@{host}:554/{stream}"
    return streamURL


def redactStreamSource(stream_url: str) -> str:
    """Mask embedded credentials in a stream URL before logging."""
    try:
        parts = urllib.parse.urlsplit(stream_url)
    except ValueError:
        return "[REDACTED_STREAM_URL]"
    if "@" not in parts.netloc:
        if not parts.netloc and "://" in stream_url and "@" in stream_url:
            return "[REDACTED_STREAM_URL]"
        return stream_url
    userinfo, hostinfo = parts.netloc.rsplit("@", 1)
    if ":" in userinfo:
        user, password = userinfo.split(":", 1)
        redacted_user = "HIDDEN_USERNAME" if user else ""
        redacted_password = "HIDDEN_PASSWORD" if password else ""
        redacted_userinfo = f"{redacted_user}:{redacted_password}"
    else:
        redacted_userinfo = "HIDDEN_USERNAME" if userinfo else ""
    return urllib.parse.urlunsplit(
        (
            parts.scheme,
            f"{redacted_userinfo}@{hostinfo}",
            parts.path,
            parts.query,
            parts.fragment,
        )
    )


def pytapoLog(msg):
    LOGGER.debug(f"[pytapo] {msg}")


def pytapoWarnLog(msg):
    LOGGER.warning(f"[pytapo] {msg}")


def isKLAP(host, port, timeout=2):
    try:
        url = f"http://{host}:{port}"
        response = requests.get(url, timeout=timeout)
        return "200 OK" in response.text
    except requests.RequestException:
        return False


def registerController(
    host,
    control_port,
    username,
    password,
    password_cloud="",
    super_secret_key="",
    device_id=None,
    is_klap=None,
    hass=None,
    transport=None,
):
    selected_transport_method = (
        hass.data.get(DOMAIN_CONFIG, {}).get(CONF_TRANSPORT_METHOD)
        if hass is not None
        else None
    )
    LOGGER.debug(
        f"Creating Tapo controller with transport method {selected_transport_method}."
    )

    return Tapo(
        host,
        username,
        password,
        password_cloud,
        super_secret_key,
        device_id,
        reuseSession=False,
        printDebugInformation=pytapoLog,
        printWarnInformation=pytapoWarnLog,
        retryStok=False,
        controlPort=control_port,
        isKLAP=is_klap,
        hass=hass,
        transportMethod=selected_transport_method,
        transport=transport,
    )


def isOpen(ip, port):
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(3)
    try:
        s.connect((ip, int(port)))
        s.shutdown(2)
        return True
    except Exception:
        return False


def getDataPath():
    return os.path.abspath(
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")
    )


def getConfiguredColdDirPath(entry):
    return entry.data.get(MEDIA_SYNC_COLD_STORAGE_PATH) or os.path.join(
        getDataPath(), ".storage", DOMAIN, entry.entry_id
    )


def moveMediaStorage(source, destination):
    """Move media on the executor, keeping the source until all copies succeed.

    Identical destination files allow a failed/interrupted move to be retried.
    Conflicting files are never overwritten.
    """
    source = pathlib.Path(source).resolve()
    destination = pathlib.Path(destination).resolve()
    if source == destination:
        return
    if source in destination.parents or destination in source.parents:
        raise ValueError("Cold storage paths must not overlap")

    def raiseWalkError(error):
        raise error

    files = []
    for folder in ("videos", "thumbs"):
        directory = source / folder
        if directory.is_symlink():
            raise ValueError(f"Media directory is a symlink: {directory}")
        dest_directory = destination / folder
        if dest_directory.is_symlink():
            raise ValueError(f"Media directory is a symlink: {dest_directory}")
        try:
            directory.lstat()
        except FileNotFoundError:
            continue
        for root, dirnames, names in os.walk(directory, onerror=raiseWalkError):
            for dirname in dirnames:
                subdir = pathlib.Path(root) / dirname
                if subdir.is_symlink():
                    raise ValueError(f"Media directory is a symlink: {subdir}")
            for name in names:
                path = pathlib.Path(root) / name
                if path.is_symlink():
                    raise ValueError(f"Media file is a symlink: {path}")
                target = destination / path.relative_to(source)
                if target.is_symlink():
                    raise ValueError(f"Media file is a symlink: {target}")
                if target.exists() and not filecmp.cmp(path, target, shallow=False):
                    raise FileExistsError(f"Different media file already exists: {target}")
                files.append((path, target))
    for path, target in files:
        if not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            checkInsideStorage(str(target.parent), str(destination))
            temporary = target.with_name(target.name + ".moving")
            try:
                try:
                    source_fd = os.open(
                        path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                    )
                except OSError as err:
                    if path.is_symlink():
                        raise ValueError(f"Media file is a symlink: {path}") from err
                    raise
                with os.fdopen(source_fd, "rb") as src, open(temporary, "wb") as dst:
                    st = os.fstat(src.fileno())
                    shutil.copyfileobj(src, dst)
                os.utime(temporary, ns=(st.st_atime_ns, st.st_mtime_ns))
                temporary.replace(target)
            finally:
                temporary.unlink(missing_ok=True)
    for path, _ in files:
        path.unlink()
    for folder in ("videos", "thumbs"):
        directory = source / folder
        if directory.exists():
            for path in sorted(directory.rglob("*"), reverse=True):
                if path.is_dir():
                    path.rmdir()
            directory.rmdir()
    if source.exists() and not any(source.iterdir()):
        source.rmdir()


def getColdDirPathForEntry(hass: HomeAssistant, entry_id: str):
    # Fast retrieval of path without file IO
    if (
        entry_id in hass.data[DOMAIN]
        and hass.data[DOMAIN][entry_id]["mediaSyncColdDir"] is not False
    ):
        return hass.data[DOMAIN][entry_id]["mediaSyncColdDir"].rstrip("/")

    if entry_id in hass.data[DOMAIN]:
        entry: ConfigEntry = hass.data[DOMAIN][entry_id]["entry"]
    else:  # if device is disabled, get entry from HA storage
        entry: ConfigEntry = hass.config_entries.async_get_entry(entry_id)

    coldDirPath = getConfiguredColdDirPath(entry)

    if entry_id in hass.data[DOMAIN]:
        pathlib.Path(coldDirPath + "/videos").mkdir(parents=True, exist_ok=True)
        pathlib.Path(coldDirPath + "/thumbs").mkdir(parents=True, exist_ok=True)
        hass.data[DOMAIN][entry_id]["mediaSyncColdDir"] = coldDirPath

    return coldDirPath.rstrip("/")


def getHotDirPathForEntry(hass: HomeAssistant, entry_id: str):
    if (
        entry_id in hass.data[DOMAIN]
        and hass.data[DOMAIN][entry_id]["mediaSyncHotDir"] is not False
    ):
        return hass.data[DOMAIN][entry_id]["mediaSyncHotDir"].rstrip("/")

    hotDirPath = os.path.join(getDataPath(), f"www/{DOMAIN}/{entry_id}/")

    if entry_id in hass.data[DOMAIN]:
        if hass.data[DOMAIN][entry_id]["mediaSyncHotDir"] is False:
            pathlib.Path(hotDirPath + "/videos").mkdir(parents=True, exist_ok=True)
            pathlib.Path(hotDirPath + "/thumbs").mkdir(parents=True, exist_ok=True)
            hass.data[DOMAIN][entry_id]["mediaSyncHotDir"] = hotDirPath

        hotDirPath = hass.data[DOMAIN][entry_id]["mediaSyncHotDir"]
    return hotDirPath.rstrip("/")


async def getRecordings(hass, entryData, tapoController, date):
    LOGGER.debug("Getting recordings for date " + date + "...")
    childID = ""
    if entryData["isChild"]:
        childID = entryData["camData"]["basic_info"]["dev_id"]
    recordingsForDay = []
    try:
        recordingsForDay = await hass.async_add_executor_job(
            tapoController.getRecordings, date
        )
        if recordingsForDay is not None:
            for recording in recordingsForDay:
                for recordingKey in recording:
                    entryData["mediaScanResult"][
                        ((childID + "-") if childID != "" else "")
                        + str(recording[recordingKey]["startTime"])
                        + "-"
                        + str(recording[recordingKey]["endTime"])
                    ] = True
    except Exception as err:
        if "-71105" in str(err):
            LOGGER.debug(
                f"Received error -71105 when browsing for recordings for day {date}: {err}. Assuming no recordings."
            )
        else:
            raise err
    return recordingsForDay


def validateDeviceID(device_id):
    """Reject device IDs that cannot safely form a path component."""
    if (
        not isinstance(device_id, str)
        or re.fullmatch(r"[A-Za-z0-9_-]+", device_id) is None
    ):
        raise ValueError("Invalid device ID: use ASCII letters, digits, '_' or '-'")
    return device_id


def getEntryStorageFile(config_entry, child_id=""):
    if child_id != "":
        validateDeviceID(child_id)
    return f"tapo_control_{config_entry.entry_id}{child_id}"


async def getRecordingEventStartTimes(hass, tapoController, startTime, endTime):
    """Get detection timestamps without getEvents()'s computer-time conversion."""
    startIndex = 0
    eventStarts = set()
    while True:
        response = await hass.async_add_executor_job(
            tapoController.executeFunction,
            "searchDetectionList",
            {
                "playback": {
                    "search_detection_list": {
                        "start_index": startIndex,
                        "end_index": startIndex + 999,
                        "channel": 0,
                        "start_time": startTime,
                        "end_time": endTime,
                    }
                }
            },
        )
        events = response["playback"]["search_detection_list"]
        pageStarts = {int(event["start_time"]) for event in events}
        if events and startIndex and not pageStarts.difference(eventStarts):
            raise RuntimeError("Detection event pagination did not advance")
        eventStarts.update(pageStarts)
        if len(events) < 1000:
            return sorted(eventStarts)
        startIndex += len(events)


async def preloadRecordingThumbnails(
    hass, entryData, entry_id, recordingsByDate, *, browsing=False
):
    """Preload only unchecked recordings, using raw detection-event timestamps."""
    lock = entryData.setdefault("thumbnailPreloadLock", asyncio.Lock())
    async with lock:
        options = entryData["entry"].data
        cache = options.get(MEDIA_THUMBNAIL_CACHE, False)
        preload = options.get(MEDIA_THUMBNAIL_PRELOAD, True)
        if not (cache or preload):
            return
        if not browsing and not (cache and preload):
            return
        tasks = (entryData.get("manualDownloadTask"), entryData.get("mediaSyncTask"))
        if (
            entryData.get("isDownloadingStream")
            or entryData.get("runningMediaSync")
            or any(task and not task.done() for task in tasks)
        ):
            return
        entryData["thumbnailPreloadRunning"] = True
        try:
            await _preloadRecordingThumbnails(hass, entryData, entry_id, recordingsByDate)
        except Exception as err:
            LOGGER.warning(
                "Unable to preload thumbnails for %s: %s", entryData["name"], err
            )
            LOGGER.debug("Thumbnail preload exception", exc_info=True)
        finally:
            entryData["thumbnailPreloadRunning"] = False


async def _preloadRecordingThumbnails(hass, entryData, entry_id, recordingsByDate):
    tapoController = entryData["controller"]
    childID = (
        entryData["camData"]["basic_info"]["dev_id"] if entryData["isChild"] else ""
    )
    processed = entryData.setdefault("thumbnailProcessed", {})
    cache = entryData["entry"].data.get(MEDIA_THUMBNAIL_CACHE, False)
    thumbnails = {}
    thumbnailDates = {}
    thumbnailRecordings = {}
    stoppedDays = entryData.setdefault("thumbnailPreloadStoppedDays", set())
    for date, recordings in recordingsByDate.items():
        if date in stoppedDays:
            continue
        checked = processed.setdefault(date, set())
        current = {
            (int(recording["startTime"]), int(recording["endTime"]))
            for result in recordings
            for recording in result.values()
        }
        # Drop expired intervals, including the previous end of a growing recording.
        checked.intersection_update(current)
        missing = []
        for startTime, endTime in sorted(current - checked):
            if endTime <= startTime:
                continue
            filePathThumb = getColdFile(
                hass, entry_id, startTime, endTime, "thumbs", childID=childID
            )
            if await hass.async_add_executor_job(os.path.exists, filePathThumb):
                if cache:
                    checked.add((startTime, endTime))
                continue
            missing.append((startTime, endTime, filePathThumb))
        if not missing:
            continue

        # Merge overlapping/adjacent intervals without querying already-checked gaps.
        periods = []
        for startTime, endTime, _ in missing:
            if periods and startTime <= periods[-1][1] + 1:
                periods[-1][1] = max(periods[-1][1], endTime)
            else:
                periods.append([startTime, endTime])
        try:
            eventStarts = set()
            for startTime, endTime in periods:
                LOGGER.debug(
                    "Thumbnail event lookup for %s on %s: start_time=%s, end_time=%s",
                    entryData["name"],
                    date,
                    startTime,
                    endTime,
                )
                eventStarts.update(
                    await getRecordingEventStartTimes(
                        hass, tapoController, startTime, endTime
                    )
                )
            eventStarts = sorted(eventStarts)
            LOGGER.debug(
                "Thumbnail preload for %s on %s: unchecked=%s, event_times=%s",
                entryData["name"],
                date,
                len(missing),
                len(eventStarts),
            )
            for startTime, endTime, filePathThumb in missing:
                index = bisect_left(eventStarts, startTime)
                if index == len(eventStarts) or eventStarts[index] >= endTime:
                    checked.add((startTime, endTime))
                    continue
                eventStart = eventStarts[index]
                thumbnails.setdefault(eventStart, []).append(filePathThumb)
                thumbnailDates[eventStart] = date
                thumbnailRecordings[filePathThumb] = (date, (startTime, endTime))
        except Exception as err:
            LOGGER.warning(
                "Unable to find thumbnail events for %s on %s: %s",
                entryData["name"],
                date,
                err,
            )

    if thumbnails:
        snapshotTimeout = 8
        loop = asyncio.get_running_loop()
        batchStarted = loop.time()
        savedCount = 0
        missingCount = 0
        selectedDate = None
        LOGGER.debug(
            "Downloading %s recording thumbnails for %s in one media session "
            "(sequential requests, no-data timeout=%ss per request)...",
            len(thumbnails),
            entryData["name"],
            snapshotTimeout,
        )
        try:
            async with aclosing(
                getRecordingSnapshots(
                    tapoController, list(thumbnails), timeout=snapshotTimeout
                )
            ) as snapshots:
                for index, (startTime, filePaths) in enumerate(
                    thumbnails.items(), start=1
                ):
                    date = thumbnailDates[startTime]
                    if date != selectedDate:
                        # Video downloads also select the day before requesting media.
                        LOGGER.debug(
                            "Selecting recording day %s before thumbnail requests for %s",
                            date,
                            entryData["name"],
                        )
                        await hass.async_add_executor_job(
                            tapoController.getRecordings, date
                        )
                        selectedDate = date
                    LOGGER.debug(
                        "Thumbnail %s/%s for %s: requesting start_time=%s "
                        "(unmodified detection-event timestamp), date=%s, paths=%s",
                        index,
                        len(thumbnails),
                        entryData["name"],
                        startTime,
                        date,
                        filePaths,
                    )
                    requestStarted = loop.time()
                    image = await anext(snapshots)
                    requestElapsed = loop.time() - requestStarted
                    if image:
                        writeStarted = loop.time()
                        for filePathThumb in filePaths:
                            await hass.async_add_executor_job(
                                saveThumbnail, filePathThumb, image
                            )
                            date, recordingKey = thumbnailRecordings[filePathThumb]
                            if cache:
                                processed[date].add(recordingKey)
                        savedCount += 1
                        LOGGER.debug(
                            "Thumbnail %s/%s for %s: saved %s bytes, "
                            "snapshot=%.3fs, disk=%.3fs",
                            index,
                            len(thumbnails),
                            entryData["name"],
                            len(image),
                            requestElapsed,
                            loop.time() - writeStarted,
                        )
                    else:
                        missingCount += 1
                        # other days may still have thumbnails, e.g. newer ones on a hub
                        stoppedDays.add(date)
                        LOGGER.debug(
                            "Thumbnail %s/%s for %s: no JPEG returned after %.3fs "
                            "for start_time=%s (no-data timeout=%ss). "
                            "See pytapo.media_stream.session logs for response/timeout details.",
                            index,
                            len(thumbnails),
                            entryData["name"],
                            requestElapsed,
                            startTime,
                            snapshotTimeout,
                        )
                        LOGGER.info(
                            "Stopping thumbnail preload for %s after no JPEG was "
                            "returned; skipping %s remaining requests until reload. "
                            "Thumbnails will still be generated from downloaded videos.",
                            entryData["name"],
                            len(thumbnails) - index,
                        )
                        break
        except Exception as err:
            LOGGER.warning(
                "Unable to cache recording thumbnails for %s: %s",
                entryData["name"],
                err,
            )
            LOGGER.debug("Thumbnail batch exception", exc_info=True)
        finally:
            LOGGER.debug(
                "Thumbnail batch ended for %s: saved=%s, no_image=%s, "
                "remaining=%s, elapsed=%.3fs",
                entryData["name"],
                savedCount,
                missingCount,
                len(thumbnails) - savedCount - missingCount,
                loop.time() - batchStarted,
            )


def checkInsideStorage(path, storageDirPath):
    """Raise if path, symlinks followed, leaves the storage directory (executor).

    The lexical isPathInside() check runs on the event loop for every
    recording; this one looks at the file system and belongs in the executor.
    """
    storage = os.path.realpath(storageDirPath)
    real = os.path.realpath(path)
    if os.path.commonpath([storage, real]) != storage:
        raise ValueError("Media path escapes storage: " + path)


def prepareColdDir(coldDirPath, folder):
    """Create videos/ or thumbs/ and check where it really points (executor)."""
    path = os.path.join(coldDirPath, folder)
    # Creating it also refreshes a stale listing of a network share.
    os.makedirs(path, 0o777, exist_ok=True)
    checkInsideStorage(path, coldDirPath)
    return path


def listColdFiles(coldDirPath):
    """Return the file names in videos/ and thumbs/ of cold storage (executor).

    Symlinked files are left out, so they count as missing.
    """
    files = {}
    for folder in ("videos", "thumbs"):
        path = prepareColdDir(coldDirPath, folder)
        with os.scandir(path) as entries:
            files[folder] = {entry.name for entry in entries if not entry.is_symlink()}
    return files


def coldFileOnDisk(filePath):
    """Whether a cold storage file exists as a real file inside it (executor)."""
    if os.path.islink(filePath):
        return False
    if not os.path.exists(filePath):
        return False
    # filePath is <cold storage>/<folder>/<file>
    checkInsideStorage(filePath, os.path.dirname(os.path.dirname(filePath)))
    return True


def copyColdFile(coldFilePath, hotFilePath, coldDirPath):
    """Copy a cold storage file without following a symlink to it (executor)."""
    checkInsideStorage(os.path.dirname(coldFilePath), coldDirPath)
    try:
        source = os.open(coldFilePath, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError as err:
        if os.path.islink(coldFilePath):
            raise ValueError("Media file is a symlink: " + coldFilePath) from err
        raise
    with os.fdopen(source, "rb") as src, open(hotFilePath, "wb") as dst:
        shutil.copyfileobj(src, dst)


async def getColdFiles(hass, entry_id):
    """List cold storage once per run instead of checking every recording."""
    coldDirPath = getColdDirPathForEntry(hass, entry_id)
    return await hass.async_add_executor_job(listColdFiles, coldDirPath)


async def findMedia(hass, entryData, entry, recordingsList=None):
    entry_id = entry.entry_id
    LOGGER.debug("Finding media for " + entryData["name"] + "...")
    entryData["initialMediaScanDone"] = False
    entryData["thumbnailProcessed"] = {}
    entryData["thumbnailPreloadStoppedDays"] = set()
    childID = ""
    if entryData["isChild"]:
        childID = entryData["camData"]["basic_info"]["dev_id"]
    tapoController: Tapo = entryData["controller"]

    try:
        if recordingsList is None:
            recordingsList = await hass.async_add_executor_job(
                tapoController.getRecordingsList
            )
        coldFiles = await getColdFiles(hass, entry_id)
        mediaScanResult = {}
        recordingsByDate = {}
        recordingsWithVideo = []
        failedDays = []
        for searchResult in recordingsList:
            for key in searchResult:
                day = searchResult[key]["date"]
                LOGGER.debug(f"Getting media for day {day}...")
                try:
                    recordingsForDay = await getRecordings(
                        hass, entryData, tapoController, day
                    )
                except Exception as err:
                    # One slow or failing day must not throw away every other
                    # day of the scan: retry it once, then skip it for now.
                    LOGGER.debug(f"Listing day {day} failed ({err}), retrying once...")
                    await asyncio.sleep(2)
                    try:
                        recordingsForDay = await getRecordings(
                            hass, entryData, tapoController, day
                        )
                    except Exception as err:
                        LOGGER.warning(
                            "Could not list recordings of %s for day %s, skipping it for now: %s",
                            entryData["name"],
                            day,
                            err,
                        )
                        failedDays.append(day)
                        continue
                LOGGER.debug(
                    f"Looping through recordings for day {searchResult[key]['date']}..."
                )
                recordingsByDate[searchResult[key]["date"]] = recordingsForDay
                for recording in recordingsForDay:
                    for recordingKey in recording:
                        filePathVideo = getColdFile(
                            hass,
                            entry_id,
                            recording[recordingKey]["startTime"],
                            recording[recordingKey]["endTime"],
                            "videos",
                            childID=childID,
                        )
                        mediaScanResult[
                            ((childID + "-") if childID != "" else "")
                            + str(recording[recordingKey]["startTime"])
                            + "-"
                            + str(recording[recordingKey]["endTime"])
                        ] = True
                        if os.path.basename(filePathVideo) in coldFiles["videos"]:
                            recordingsWithVideo.append(recording[recordingKey])

        # Bulk thumbnail downloads can keep a sleeping camera awake for minutes.
        # Battery cameras still preload the selected day when the user browses it.
        if not entryData.get("isRunningOnBattery"):
            await preloadRecordingThumbnails(hass, entryData, entry_id, recordingsByDate)

        # Keep the ffmpeg fallback for downloaded videos without a camera thumbnail.
        for recording in recordingsWithVideo:
            await processDownload(
                hass,
                entry_id,
                entryData,
                recording["startTime"],
                recording["endTime"],
                coldFiles,
            )
        if failedDays:
            # Keep what was found, but do not mark the scan as done: cleanup
            # deletes local files missing from mediaScanResult, and the days
            # that could not be listed would look empty.
            entryData["mediaScanResult"].update(mediaScanResult)
            entryData["mediaScanFailures"] = entryData.get("mediaScanFailures", 0) + 1
            LOGGER.warning(
                "Media scan for %s is incomplete, %d day(s) could not be listed (%s). "
                "Recordings found so far are available; the scan will be retried later.",
                entryData["name"],
                len(failedDays),
                ", ".join(failedDays),
            )
            return

        LOGGER.debug("Found media for " + entryData["name"] + ".")
        entryData["mediaScanResult"] = mediaScanResult
        entryData["mediaScanFailures"] = 0
        entryData["initialMediaScanDone"] = True

        await mediaCleanup(hass, entry, entryData)
    except Exception as err:
        LOGGER.warning(
            "Media scan failed for %s; will retry at the media polling interval: %s",
            entryData["name"],
            err,
        )
    finally:
        entryData["initialMediaScanRunning"] = False


def saveThumbnail(filePath, image):
    """Publish a complete thumbnail in cold storage from the executor."""
    path = pathlib.Path(filePath)
    temporaryPath = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb", dir=path.parent, prefix=".tapo-", suffix=".tmp", delete=False
        ) as temporary:
            temporaryPath = pathlib.Path(temporary.name)
            temporary.write(image)
        temporaryPath.replace(path)
    finally:
        if temporaryPath is not None:
            temporaryPath.unlink(missing_ok=True)


async def coldFileExists(hass, filePath, coldFiles, folder):
    """Check a cold storage file against a listing, or the share if not listed.

    A file missing from the listing may have been written since, so it is
    looked up in the executor before it counts as missing.
    """
    if coldFiles is not None and os.path.basename(filePath) in coldFiles[folder]:
        return True
    if not await hass.async_add_executor_job(coldFileOnDisk, filePath):
        return False
    if coldFiles is not None:
        coldFiles[folder].add(os.path.basename(filePath))
    return True


async def processDownload(
    hass,
    entry_id: int,
    entryData: dict,
    startDate: int,
    endDate: int,
    coldFiles: dict | None = None,
):
    childID = ""
    if entryData["isChild"]:
        childID = entryData["camData"]["basic_info"]["dev_id"]
    filePath = getFileName(startDate, endDate, False, childID=childID)

    coldFilePath = getColdFile(
        hass, entry_id, startDate, endDate, "videos", childID=childID
    )

    if not await coldFileExists(hass, coldFilePath, coldFiles, "videos"):
        raise Unresolvable("Failed to get file from cold storage: " + coldFilePath)

    if filePath not in entryData["downloadedStreams"]:
        # Store download metadata in a consistent format for media browsing.
        entryData["downloadedStreams"][filePath] = {
            "startDate": startDate,
            "endDate": endDate,
        }
    mediaScanName = (
        ((childID + "-") if childID != "" else "") + str(startDate) + "-" + str(endDate)
    )
    if mediaScanName not in entryData["mediaScanResult"]:
        entryData["mediaScanResult"][mediaScanName] = True

    await generateThumb(
        hass, entry_id, startDate, endDate, childID=childID, coldFiles=coldFiles
    )


async def generateThumb(
    hass, entry_id, startDate: int, endDate: int, childID="", coldFiles=None
):
    filePathThumb = getColdFile(
        hass, entry_id, startDate, endDate, "thumbs", childID=childID
    )
    if not await coldFileExists(hass, filePathThumb, coldFiles, "thumbs"):
        filePathVideo = getColdFile(
            hass, entry_id, startDate, endDate, "videos", childID=childID
        )
        _ffmpeg = hass.data[DATA_FFMPEG]
        ffmpeg = ImageFrame(_ffmpeg.binary)
        image = await asyncio.shield(
            ffmpeg.get_image(
                filePathVideo,
                output_format=IMAGE_JPEG,
            )
        )
        await hass.async_add_executor_job(saveThumbnail, filePathThumb, image)
        if coldFiles is not None:
            coldFiles["thumbs"].add(os.path.basename(filePathThumb))
    return filePathThumb


def listDirIfExists(dirPath):
    """Names in dirPath, or none if it does not exist (executor)."""
    try:
        return os.listdir(dirPath)
    except FileNotFoundError:
        return []


def listDirWithMtime(dirPath, extension):
    """(name, modification time) of the files with extension in dirPath (executor)."""
    files = []
    for f in listDirIfExists(dirPath):
        if f.endswith(extension):
            try:
                files.append((f, os.stat(os.path.join(dirPath, f)).st_mtime))
            except FileNotFoundError:
                continue
    return files


def removeFiles(filePaths):
    """Remove files, ignoring ones already gone (executor)."""
    for filePath in filePaths:
        try:
            os.remove(filePath)
        except FileNotFoundError:
            continue


# todo: findMedia needs to run periodically because of this function!!!
async def deleteFilesNoLongerPresentInCamera(
    hass, entry_id, entryData, extension, folder
):
    LOGGER.debug("deleteFilesNoLongerPresentInCamera")
    childID = ""
    if entryData["isChild"]:
        childID = entryData["camData"]["basic_info"]["dev_id"]
    if entryData["initialMediaScanDone"] is True:
        LOGGER.debug("deleteFilesNoLongerPresentInCamera - Initial scanning done.")
        coldDirPath = getColdDirPathForEntry(hass, entry_id)
        listDirFiles = await hass.async_add_executor_job(
            listDirIfExists, coldDirPath + "/" + folder + "/"
        )
        toRemove = []
        if listDirFiles:
            LOGGER.debug("deleteFilesNoLongerPresentInCamera - path exists")
            for f in listDirFiles:
                if not f.endswith(extension):
                    #Files sometimes get deleted during download. Never delete a file a download is still using
                    continue
                fileName = f.replace(extension, "")
                filePath = os.path.join(coldDirPath + "/" + folder + "/", f)
                if (
                    (entryData["isChild"] is False and fileName.count("-") == 1)
                    or (
                        (entryData["isChild"] is True and fileName.count("-") == 2)
                        and childID in fileName
                    )
                ) and fileName not in entryData["mediaScanResult"]:
                    LOGGER.debug(
                        "[deleteFilesNoLongerPresentInCamera] Removing "
                        + filePath
                        + " ("
                        + fileName
                        + ")..."
                    )
                    entryData["downloadedStreams"].pop(
                        fileName,
                        None,
                    )
                    toRemove.append(filePath)
        await hass.async_add_executor_job(removeFiles, toRemove)


async def deleteColdFilesOlderThanMaxSyncTime(
    hass, entry, entryData, extension, folder
):
    childID = ""
    if entryData["isChild"]:
        childID = entryData["camData"]["basic_info"]["dev_id"]
    entry_id = entry.entry_id
    mediaSyncHours = entry.data.get(MEDIA_SYNC_HOURS)

    if mediaSyncHours != "":
        coldDirPath = getColdDirPathForEntry(hass, entry_id)
        tapoController: Tapo = entryData["controller"]
        timeCorrection = await hass.async_add_executor_job(
            tapoController.getTimeCorrection
        )
        mediaSyncTime = int(mediaSyncHours) * 60 * 60
        entry_id = entry.entry_id
        ts = datetime.datetime.utcnow().timestamp()
        # Only files with the extension: files sometimes get deleted during
        # download, never delete a file a download is still using.
        listDirFiles = await hass.async_add_executor_job(
            listDirWithMtime, coldDirPath + "/" + folder + "/", extension
        )
        toRemove = []
        if listDirFiles:
            for f, last_modified in listDirFiles:
                fileName = f.replace(extension, "")
                filePath = os.path.join(coldDirPath + "/" + folder + "/", f)
                splitFileName = fileName.split("-")
                if (entryData["isChild"] is False and fileName.count("-") == 1) or (
                    (entryData["isChild"] is True and fileName.count("-") == 2)
                    and childID in fileName
                ):
                    endTS = int(fileName.split("-")[len(splitFileName) - 1])
                    if (endTS < (int(ts) - (int(mediaSyncTime) + timeCorrection))) and (
                        ts - last_modified > int(mediaSyncTime)
                    ):
                        LOGGER.debug(
                            "[deleteColdFilesOlderThanMaxSyncTime] Removing "
                            + filePath
                            + " ("
                            + fileName
                            + ") because it's older than "
                            + str(mediaSyncTime)
                            + " seconds..."
                        )
                        entryData["downloadedStreams"].pop(
                            fileName,
                            None,
                        )
                        toRemove.append(filePath)
                else:
                    LOGGER.debug(
                        "[deleteColdFilesOlderThanMaxSyncTime] Ignoring "
                        + filePath
                        + " ("
                        + fileName
                        + ") because of incorrect file name format..."
                    )
        await hass.async_add_executor_job(removeFiles, toRemove)


def cleanupTemporaryThumbnails(coldDirPath, hotDirPath, preload):
    """Expire thumbnails without downloaded videos, including their web copies."""
    cold = pathlib.Path(coldDirPath)
    hot = pathlib.Path(hotDirPath) / "thumbs"
    now = time.time()
    expired = []
    expiredHashes = set()
    # One listing instead of a check per thumbnail; this runs every minute
    # and the videos can be on a network share
    try:
        videos = set(os.listdir(cold / "videos"))
    except FileNotFoundError:
        videos = set()
    for thumbnail in (cold / "thumbs").glob("*.jpg"):
        video = thumbnail.stem + ".mp4"
        # A video missing from the listing may have been written since
        if video in videos or (cold / "videos" / video).exists():
            continue
        try:
            if preload and now - thumbnail.stat().st_mtime < THUMBNAIL_CACHE_SECONDS:
                continue
            parts = thumbnail.stem.rsplit("-", 2)
            if len(parts) == 2:
                childID = ""
                start, end = parts
            elif len(parts) == 3:
                childID, start, end = parts
            else:
                continue
            expiredHashes.add(getFileName(start, end, True, childID=childID))
            expired.append(thumbnail)
        except FileNotFoundError:
            # Another media cleanup may have removed the file already.
            continue
    if expired:
        for cached in hot.glob("*.jpg"):
            if cached.name[:32] in expiredHashes:
                cached.unlink(missing_ok=True)
        for thumbnail in expired:
            thumbnail.unlink(missing_ok=True)


async def cleanupThumbnailCache(hass, entry, now=None):
    if entry.data.get(MEDIA_THUMBNAIL_CACHE, False):
        return
    cold = await hass.async_add_executor_job(getColdDirPathForEntry, hass, entry.entry_id)
    hot = await hass.async_add_executor_job(getHotDirPathForEntry, hass, entry.entry_id)
    await hass.async_add_executor_job(
        cleanupTemporaryThumbnails,
        cold,
        hot,
        entry.data.get(MEDIA_THUMBNAIL_PRELOAD, True),
    )


async def mediaCleanup(hass, entry, deviceData):
    entry_id = entry.entry_id

    childID = ""
    if deviceData["isChild"]:
        childID = deviceData["camData"]["basic_info"]["dev_id"]

    LOGGER.debug(
        "Initiating media cleanup for entity "
        + entry_id
        + ", child ID:'"
        + childID
        + "'..."
    )

    ts = datetime.datetime.utcnow().timestamp()
    deviceData["lastMediaCleanup"] = ts
    hotDirPath = getHotDirPathForEntry(hass, entry_id)

    # clean cache files from old HA instance
    LOGGER.debug(
        "Removing cache files from old HA instances for entity "
        + entry_id
        + ", child ID:'"
        + childID
        + "..."
    )

    await deleteFilesNotIncluding(hass, hotDirPath + "/videos/", UUID)
    await deleteFilesNotIncluding(hass, hotDirPath + "/thumbs/", UUID)

    await deleteFilesNoLongerPresentInCamera(
        hass, entry_id, deviceData, ".mp4", "videos"
    )
    await deleteFilesNoLongerPresentInCamera(
        hass, entry_id, deviceData, ".jpg", "thumbs"
    )

    await deleteColdFilesOlderThanMaxSyncTime(hass, entry, deviceData, ".mp4", "videos")
    # Keep thumbnails until their recording disappears from the camera.

    # Delete everything other than HOT_DIR_DELETE_TIME seconds from hot storage
    LOGGER.debug(
        "Deleting hot storage files older than "
        + str(HOT_DIR_DELETE_TIME)
        + " seconds for entity "
        + entry_id
        + ", child ID:'"
        + childID
        + "..."
    )
    await deleteFilesOlderThan(hass, hotDirPath + "/videos/", HOT_DIR_DELETE_TIME)
    await deleteFilesOlderThan(hass, hotDirPath + "/thumbs/", HOT_DIR_DELETE_TIME)


async def deleteDir(hass, dirPath):
    if (
        dirPath != "/"
        and "tapo_control/" in dirPath
        and await hass.async_add_executor_job(os.path.isdir, dirPath)
    ):
        LOGGER.debug("Deleting folder " + dirPath + "...")
        await hass.async_add_executor_job(shutil.rmtree, dirPath)


async def deleteFilesOlderThan(hass: HomeAssistant, dirPath, deleteOlderThan):
    now = datetime.datetime.utcnow().timestamp()
    listDirFiles = await hass.async_add_executor_job(listDirWithMtime, dirPath, "")
    toRemove = []
    for f, last_modified in listDirFiles:
        filePath = os.path.join(dirPath, f)
        if now - last_modified > deleteOlderThan:
            LOGGER.debug("[deleteFilesOlderThan] Removing " + filePath + "...")
            toRemove.append(filePath)
    await hass.async_add_executor_job(removeFiles, toRemove)


async def deleteFilesNotIncluding(hass: HomeAssistant, dirPath, includingString):
    listDirFiles = await hass.async_add_executor_job(listDirIfExists, dirPath)
    toRemove = []
    for f in listDirFiles:
        filePath = os.path.join(dirPath, f)
        if includingString not in filePath:
            LOGGER.debug("[deleteFilesOlderThan] Removing " + filePath + "...")
            toRemove.append(filePath)
    await hass.async_add_executor_job(removeFiles, toRemove)


async def async_update_sync_sensors(hass: HomeAssistant, entry_id: str, device: dict):
    """Force an immediate update of media sync sensors for the given device."""
    if DOMAIN not in hass.data or entry_id not in hass.data[DOMAIN]:
        return
    for entity in hass.data[DOMAIN][entry_id]["entities"]:
        if (
            entity["entry"] is device
            and entity["entity"].__class__.__name__ == "TapoSyncSensor"
        ):
            entity["entity"].updateTapo(None)
            # async_write_ha_state is sync for non-entity_component updates; do not await.
            entity["entity"].async_write_ha_state()


def processDownloadStatus(
    hass: HomeAssistant,
    entry_id: str,
    entryData,
    date: str,
    allRecordingsCount: int,
    recordingCount: int = False,
    progress_callback: Optional[
        Callable[[str, Optional[float], Optional[float]], None]
    ] = None,
):
    def processUpdate(status):
        LOGGER.debug(status)
        message = ""
        current = None
        total = None
        if isinstance(status, str):
            message = status
        else:
            message = (
                status["currentAction"]
                + " "
                + date
                + (
                    f" ({recordingCount} / {allRecordingsCount})"
                    if recordingCount is not False
                    else ""
                )
                + (
                    ": " + str(round(status["progress"])) + " / " + str(status["total"])
                    if status["total"] > 0
                    else ""
                )
            )
            current = status.get("progress")
            total = status.get("total")

        entryData["downloadProgress"] = message
        entryData["lastMediaSyncActivity"] = datetime.datetime.utcnow().timestamp()
        if progress_callback is not None:
            progress_callback(message, current, total)
        hass.async_create_task(async_update_sync_sensors(hass, entry_id, entryData))

    return processUpdate


def isPathInside(path, directory):
    """Whether path stays inside directory, decided on the text of the paths alone.

    Media sync calls this for every recording on the event loop. Path.resolve()
    looks up every component on the file system (twice per call), which on a
    network share blocked the loop for seconds. This catches "..", absolute
    or otherwise escaping names; symlinks are checked in the executor where
    the folders are listed and the files are used (checkInsideStorage).
    """
    directory = os.path.normpath(directory)
    return os.path.commonpath([directory, os.path.normpath(path)]) == directory


def getFileName(startDate: int, endDate: int, encrypted=False, childID=""):
    if childID != "":
        validateDeviceID(childID)
    startDate = int(startDate)
    endDate = int(endDate)
    if encrypted:
        return hashlib.md5(
            (str(childID) + str(startDate) + str(endDate)).encode()
        ).hexdigest()
    else:
        return (
            ((str(childID) + "-") if childID != "" else "")
            + str(startDate)
            + "-"
            + str(endDate)
        )


def getColdFile(
    hass: HomeAssistant,
    entry_id: str,
    startDate: int,
    endDate: int,
    folder: str,
    childID="",
):
    coldDirPath = getColdDirPathForEntry(hass, entry_id)
    fileName = getFileName(startDate, endDate, False, childID=childID)

    if folder == "videos":
        extension = ".mp4"
    elif folder == "thumbs":
        extension = ".jpg"
    else:
        raise Unresolvable("Incorrect folder specified: " + folder)
    coldFilePath = coldDirPath + "/" + folder + "/" + fileName + extension
    if not isPathInside(coldFilePath, coldDirPath):
        raise ValueError("Media path escapes cold storage")
    return coldFilePath


async def getHotFile(
    hass: HomeAssistant,
    entry_id: str,
    startDate: int,
    endDate: int,
    folder: str,
    childID="",
):
    coldFilePath = getColdFile(
        hass, entry_id, startDate, endDate, folder, childID=childID
    )
    hotDirPath = getHotDirPathForEntry(hass, entry_id)
    extension = pathlib.Path(coldFilePath).suffix
    fileNameEncrypted = getFileName(startDate, endDate, True, childID=childID)
    hotFilePath = f"{hotDirPath}/{folder}/{fileNameEncrypted}{UUID}{extension}"
    if not isPathInside(hotFilePath, hotDirPath):
        raise ValueError("Media path escapes hot storage")

    if not await hass.async_add_executor_job(os.path.exists, hotFilePath):
        if not await hass.async_add_executor_job(coldFileOnDisk, coldFilePath):
            raise Unresolvable("Failed to get file from cold storage: " + coldFilePath)
        await hass.async_add_executor_job(
            copyColdFile,
            coldFilePath,
            hotFilePath,
            getColdDirPathForEntry(hass, entry_id),
        )
    return hotFilePath


async def getWebFile(
    hass: HomeAssistant,
    entry_id: str,
    startDate: int,
    endDate: int,
    folder: str,
    childID="",
):
    hotFilePath = await getHotFile(
        hass, entry_id, startDate, endDate, folder, childID=childID
    )
    fileWebPath = hotFilePath[hotFilePath.index("/www/") + 5 :]  # remove ./www/

    return f"/local/{fileWebPath}"


async def getRecording(
    hass: HomeAssistant,
    tapo: Tapo,
    entry_id: str,
    entryData: dict,
    date: str,
    startDate: int,
    endDate: int,
    recordingCount: int = False,
    totalRecordingCount: int = False,
    progress_callback: Optional[
        Callable[[str, Optional[float], Optional[float]], None]
    ] = None,
    coldFiles: dict | None = None,
) -> str:
    startDate = int(startDate)
    endDate = int(endDate)

    childID = ""
    if entryData["isChild"]:
        childID = entryData["camData"]["basic_info"]["dev_id"]

    coldDirPath = getColdDirPathForEntry(hass, entry_id)
    downloadUID = getFileName(startDate, endDate, False, childID=childID)

    if coldFiles is None:
        #If the cold path is on an smb share or something similar, the videos folder gets cached but can break if something on the nas changes (folder removal or network hiccups)
        #Therefore simply create the folder unconditionally and fail fast if it already exists. This also helps in recaching the files in the folder.
        #With coldFiles, listColdFiles did this once for the whole run.
        await hass.async_add_executor_job(prepareColdDir, coldDirPath, "videos")

    coldFilePath = getColdFile(
        hass, entry_id, startDate, endDate, "videos", childID=childID
    )
    if not await coldFileExists(hass, coldFilePath, coldFiles, "videos"):
        timeCorrection = await hass.async_add_executor_job(tapo.getTimeCorrection)
        # this NEEDS to happen otherwise camera does not send data!
        allRecordings = await hass.async_add_executor_job(tapo.getRecordings, date)
        all_recordings_count = (
            len(allRecordings) if totalRecordingCount is False else totalRecordingCount
        )
        downloader = Downloader(
            tapo,
            startDate,
            endDate,
            timeCorrection,
            coldDirPath + "/videos/",
            0,
            None,
            None,
            downloadUID + ".mp4",
        )

        entryData["isDownloadingStream"] = True
        try:
            downloadedFile = await downloader.downloadFile(
                processDownloadStatus(
                    hass,
                    entry_id,
                    entryData,
                    date,
                    all_recordings_count,
                    recordingCount if recordingCount is not False else False,
                    progress_callback=progress_callback,
                )
            )
        finally:
            entryData["isDownloadingStream"] = False

        if downloadedFile["currentAction"] == "Recording in progress":
            raise Unresolvable("Recording is currently in progress.")

        if coldFiles is not None:
            # A preloaded thumbnail may have been cleaned up during the download
            coldFiles["thumbs"].discard(
                os.path.basename(
                    getColdFile(
                        hass, entry_id, startDate, endDate, "thumbs", childID=childID
                    )
                )
            )

        completion_message = "Finished download"
        entryData["downloadProgress"] = completion_message
        if progress_callback is not None:
            progress_callback(completion_message, None, None)

        hass.bus.fire(
            "tapo_control_media_downloaded",
            {
                "entry_id": entry_id,
                "startDate": startDate,
                "endDate": endDate,
                "filePath": coldFilePath,
            },
        )

    await processDownload(hass, entry_id, entryData, startDate, endDate, coldFiles)

    return coldFilePath


def areCameraPortsOpened(host, controlPort=443):
    return isOpen(host, int(controlPort)) and isOpen(host, 554) and isOpen(host, 2020)


async def isRtspStreamWorking(
    hass, host, username, password, stream: str | None = None
):
    LOGGER.debug("[isRtspStreamWorking][%s] Testing RTSP stream.", host)
    _ffmpeg = hass.data[DATA_FFMPEG]
    LOGGER.debug("[isRtspStreamWorking][%s] Creating image frame.", host)
    ffmpeg = ImageFrame(_ffmpeg.binary)
    LOGGER.debug("[isRtspStreamWorking][%s] Encoding username and password.", host)
    username = urllib.parse.quote_plus(username)
    password = urllib.parse.quote_plus(password)

    stream_path = stream or "stream1"
    auth = f"{username}:{password}@" if username or password else ""
    streaming_url = f"rtsp://{auth}{host}:554/{stream_path}"

    safe_streaming_url = redactStreamSource(streaming_url)

    LOGGER.debug(
        "[isRtspStreamWorking][%s] Getting image from %s.",
        host,
        safe_streaming_url,
    )
    image = await asyncio.shield(
        ffmpeg.get_image(
            streaming_url,
            output_format=IMAGE_JPEG,
        )
    )
    LOGGER.debug(
        "[isRtspStreamWorking][%s] Image data received.",
        host,
    )
    return not image == b""


def result_has_error(result):
    if (
        result is not False
        and "result" in result
        and "responses" in result["result"]
        and any(
            map(
                lambda x: "error_code" not in x or x["error_code"] == 0,
                result["result"]["responses"],
            )
        )
    ):
        return False
    if result is not False and (
        "error_code" not in result or result["error_code"] == 0
    ):
        return False
    else:
        return True


async def initOnvifEvents(hass, config_entry, entry_data):
    host = config_entry.data[CONF_IP_ADDRESS]
    device = TapoOnvifCamera(
        host,
        2020,
        config_entry.data[CONF_USERNAME],
        config_entry.data[CONF_PASSWORD],
        f"{os.path.dirname(onvif.__file__)}/wsdl/",
        no_cache=True,
    )
    started = time.monotonic()
    stage = "discovering ONVIF services"
    try:
        LOGGER.debug("[initOnvifEvents] Creating ONVIF connection to %s:2020...", host)
        await device.update_xaddrs()
        LOGGER.debug("[initOnvifEvents] Connection established to %s:2020.", host)
        stage = "creating device management service"
        device_mgmt = await device.create_devicemgmt_service()
        stage = "getting device information"
        LOGGER.debug("[initOnvifEvents] Getting device information from %s...", host)
        device_info = await device_mgmt.GetDeviceInformation()
        LOGGER.debug("[initOnvifEvents] Got device information from %s.", host)
        stage = "validating device information"
        if "Manufacturer" not in device_info:
            raise Exception("ONVIF device information is missing Manufacturer.")

        entry_data["eventsDevice"] = device
        entry_data["onvifManagement"] = device_mgmt
        entry_data["onvifError"] = None
        entry_data["onvifDeviceInfo"] = {
            label: value
            for label, field in (
                ("manufacturer", "Manufacturer"),
                ("model", "Model"),
                ("firmware_version", "FirmwareVersion"),
            )
            if field in device_info and (value := device_info[field])
        }
    except Exception as e:
        LOGGER.error(
            "[initOnvifEvents] Initiating ONVIF connection to %s:2020 failed: %s",
            host,
            e,
        )
        LOGGER.debug(
            "[initOnvifEvents] %s:2020 failed while %s after %.3fs (%s): %r",
            host,
            stage,
            time.monotonic() - started,
            type(e).__name__,
            e,
            exc_info=True,
        )
        entry_data["onvifError"] = f"{stage}: {type(e).__name__}"
        async_dispatcher_send(hass, SIGNAL_ONVIF_EVENTS.format(config_entry.entry_id))
    finally:
        if entry_data["eventsDevice"] is not device:
            await device.close()


def tryParseInt(value):
    try:
        return int(value)
    except Exception as e:
        LOGGER.debug("Couldnt parse as integer: %s", str(e))
        return None


def getDataForController(hass, entry, controller):
    entryData = hass.data[DOMAIN][entry.entry_id]
    if controller == entryData["controller"]:
        return entryData
    for childDevice in entryData.get("childDevices") or []:
        if controller == childDevice["controller"]:
            return childDevice
    return None


def getNightModeMap():
    return {
        "inf_night_vision": "Infrared Mode",
        "wtl_night_vision": "Full Color Mode",
        "md_night_vision": "Smart Mode",
        "dbl_night_vision": "Doorbell Mode",
        "shed_night_vision": "Scheduled Mode",
    }


def getNightModeName(value: str):
    nightModeMap = getNightModeMap()
    if value in nightModeMap:
        return nightModeMap[value]
    return value


def getNightModeValue(value: str):
    night_mode_map = getNightModeMap()
    for key, val in night_mode_map.items():
        if val == value:
            return key
    return value


def convertBasicInfo(basicInfo):
    convertedBasicInfo = basicInfo
    convertedBasicInfo["device_alias"] = base64.b64decode(basicInfo["nickname"]).decode(
        "utf-8"
    )
    convertedBasicInfo["device_model"] = basicInfo["model"]
    convertedBasicInfo["sw_version"] = basicInfo["fw_ver"]
    convertedBasicInfo["hw_version"] = basicInfo["hw_ver"]
    return convertedBasicInfo


def getIP(data):
    # KLAP report IP in this function
    if (
        "basic_info" in data
        and data["basic_info"] is not None
        and "ip" in data["basic_info"]
    ):
        return data["basic_info"]["ip"]
    # cameras report IP in this function
    elif (
        "network_ip_info" in data
        and data["network_ip_info"] is not None
        and "network" in data["network_ip_info"]
        and "wan" in data["network_ip_info"]["network"]
        and "ipaddr" in data["network_ip_info"]["network"]["wan"]
    ):
        return data["network_ip_info"]["network"]["wan"]["ipaddr"]
    return False


def motionSensitivityFromData(motionDet):
    sensitivity_map = {"low": "low", "medium": "normal", "high": "high"}
    digital_map = {"20": "low", "50": "normal", "80": "high"}

    sensitivity = motionDet.get("sensitivity")
    if sensitivity in sensitivity_map:
        return sensitivity_map[sensitivity]

    return digital_map.get(motionDet.get("digital_sensitivity"))


def detectionSensitivityFromPercentage(value):
    sensitivity = tryParseInt(value)
    if sensitivity is None:
        return None
    if sensitivity <= 33:
        return "low"
    if sensitivity <= 66:
        return "normal"
    return "high"


def extractFieldByChannel(container, field):
    if not isinstance(container, dict):
        return None
    if field in container:
        return container[field]
    per_channel = {}
    for chn_key, chn_value in container.items():
        if isinstance(chn_value, dict) and field in chn_value:
            per_channel[str(chn_key)] = chn_value[field]
    if per_channel:
        return per_channel
    return None


def getLdcImageSection(ldc_data, section):
    if not ldc_data:
        return None
    entries = ldc_data if isinstance(ldc_data, list) else [ldc_data]
    result = None
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        image = entry.get("image")
        if not isinstance(image, dict):
            continue
        section_data = image.get(section)
        if section_data is None:
            continue
        if result is None:
            result = section_data
        elif isinstance(result, dict) and isinstance(section_data, dict):
            merged = dict(result)
            merged.update(section_data)
            result = merged
        else:
            result = section_data
    return result


def ldcHasField(rawData, section, field):
    ldc_data = rawData.get("getLdc", [])
    entries = ldc_data if isinstance(ldc_data, list) else [ldc_data]
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        image = entry.get("image")
        if not isinstance(image, dict):
            continue
        section_data = image.get(section)
        if not isinstance(section_data, dict):
            continue
        if field in section_data:
            return True
        for value in section_data.values():
            if isinstance(value, dict) and field in value:
                return True
    return False


async def getCamData(hass, controller, chInfo=None):
    LOGGER.debug("getCamData")

    chn_id = []
    if chInfo:
        for lens in chInfo:
            chn_id.append(lens["chn_id"])
    data = await hass.async_add_executor_job(controller.getMost, [], chn_id)
    LOGGER.debug("Raw update data:")
    LOGGER.debug(data)

    camData = {}

    camData["raw"] = data

    camData["user"] = controller.user
    if controller.isKLAP:
        camData["basic_info"] = convertBasicInfo(data["get_device_info"][0])
    else:
        camData["basic_info"] = data["getDeviceInfo"][0]["device_info"]["basic_info"]

    if "dev_id" in camData["basic_info"]:
        validateDeviceID(camData["basic_info"]["dev_id"])

    try:
        motion_detection_data = data["getDetectionConfig"][0]["motion_detection"][
            "motion_det"
        ]
        motionDetectionData = (
            {"1": motion_detection_data} if chInfo is None else motion_detection_data
        )

        motion_detection_enabled = {
            str(key): motion_det["enabled"]
            for key, motion_det in motionDetectionData.items()
        }
        motion_detection_digital_sensitivity = {
            str(key): motion_det["digital_sensitivity"]
            for key, motion_det in motionDetectionData.items()
        }
        motion_detection_sensitivity = {
            str(key): motionSensitivityFromData(motion_det)
            for key, motion_det in motionDetectionData.items()
        }
    except Exception:
        motion_detection_enabled = None
        motion_detection_sensitivity = None
        motion_detection_digital_sensitivity = None
    camData["motion_detection_enabled"] = motion_detection_enabled
    camData["motion_detection_sensitivity"] = motion_detection_sensitivity
    camData["motion_detection_digital_sensitivity"] = (
        motion_detection_digital_sensitivity
    )

    try:
        dst_data = data["getDstRule"][0]["system"]["dst"]
    except Exception:
        dst_data = None
    camData["dst_data"] = dst_data

    try:
        clock_data = data["getClockStatus"][0]["system"]["clock_status"]
    except Exception:
        clock_data = None
    camData["clock_data"] = clock_data

    try:
        timezone_timezone = data["getTimezone"][0]["system"]["basic"]["timezone"]
    except Exception:
        timezone_timezone = None
    camData["timezone_timezone"] = timezone_timezone

    try:
        alert_event_types = data["getAlertEventType"][0]["msg_alarm"]["msg_alarm_type"]
    except Exception:
        alert_event_types = None
    camData["alert_event_types"] = alert_event_types

    try:
        timezone_zone_id = data["getTimezone"][0]["system"]["basic"]["zone_id"]
    except Exception:
        timezone_zone_id = None
    camData["timezone_zone_id"] = timezone_zone_id

    try:
        timezone_timing_mode = data["getTimezone"][0]["system"]["basic"]["timing_mode"]
    except Exception:
        timezone_timing_mode = None
    camData["timezone_timing_mode"] = timezone_timing_mode

    try:
        personDetectionData = data["getPersonDetectionConfig"][0]["people_detection"][
            "detection"
        ]
        if chInfo is None:
            personDetectionData = {"1": personDetectionData}
        person_detection_enabled = {}
        person_detection_sensitivity = {}
        for key, detectionData in personDetectionData.items():
            if not isinstance(detectionData, dict):
                continue
            key = str(key)
            person_detection_enabled[key] = detectionData.get("enabled")
            person_detection_sensitivity[key] = detectionSensitivityFromPercentage(
                detectionData.get("sensitivity")
            )
        if not person_detection_enabled:
            person_detection_enabled = None
        if not person_detection_sensitivity:
            person_detection_sensitivity = None
    except Exception:
        person_detection_enabled = None
        person_detection_sensitivity = None
    camData["person_detection_enabled"] = person_detection_enabled
    camData["person_detection_sensitivity"] = person_detection_sensitivity

    try:
        vehicleDetectionData = data["getVehicleDetectionConfig"][0][
            "vehicle_detection"
        ]["detection"]
        if chInfo is None:
            vehicleDetectionData = {"1": vehicleDetectionData}
        vehicle_detection_enabled = {}
        vehicle_detection_sensitivity = {}
        for key, detectionData in vehicleDetectionData.items():
            if not isinstance(detectionData, dict):
                continue
            key = str(key)
            vehicle_detection_enabled[key] = detectionData.get("enabled")
            vehicle_detection_sensitivity[key] = detectionSensitivityFromPercentage(
                detectionData.get("sensitivity")
            )
        if not vehicle_detection_enabled:
            vehicle_detection_enabled = None
        if not vehicle_detection_sensitivity:
            vehicle_detection_sensitivity = None
    except Exception:
        vehicle_detection_enabled = None
        vehicle_detection_sensitivity = None
    camData["vehicle_detection_enabled"] = vehicle_detection_enabled
    camData["vehicle_detection_sensitivity"] = vehicle_detection_sensitivity

    try:
        babyCryDetectionData = data["getBCDConfig"][0]["sound_detection"]["bcd"]
        babyCry_detection_enabled = babyCryDetectionData["enabled"]
        babyCry_detection_sensitivity = None

        sensitivity = babyCryDetectionData["sensitivity"]
        if sensitivity is not None:
            if sensitivity == "low":
                babyCry_detection_sensitivity = "low"
            elif sensitivity == "medium":
                babyCry_detection_sensitivity = "normal"
            else:
                babyCry_detection_sensitivity = "high"
    except Exception:
        babyCry_detection_enabled = None
        babyCry_detection_sensitivity = None
    camData["babyCry_detection_enabled"] = babyCry_detection_enabled
    camData["babyCry_detection_sensitivity"] = babyCry_detection_sensitivity

    try:
        petDetectionData = data["getPetDetectionConfig"][0]["pet_detection"][
            "detection"
        ]
        if chInfo is None:
            petDetectionData = {"1": petDetectionData}
        pet_detection_enabled = {}
        pet_detection_sensitivity = {}
        for key, detectionData in petDetectionData.items():
            if not isinstance(detectionData, dict):
                continue
            key = str(key)
            pet_detection_enabled[key] = detectionData.get("enabled")
            pet_detection_sensitivity[key] = detectionSensitivityFromPercentage(
                detectionData.get("sensitivity")
            )
        if not pet_detection_enabled:
            pet_detection_enabled = None
        if not pet_detection_sensitivity:
            pet_detection_sensitivity = None
    except Exception:
        pet_detection_enabled = None
        pet_detection_sensitivity = None
    camData["pet_detection_enabled"] = pet_detection_enabled
    camData["pet_detection_sensitivity"] = pet_detection_sensitivity

    try:
        barkDetectionData = data["getBarkDetectionConfig"][0]["bark_detection"][
            "detection"
        ]
        bark_detection_enabled = barkDetectionData["enabled"]
        bark_detection_sensitivity = None

        sensitivity = tryParseInt(barkDetectionData["sensitivity"])
        if sensitivity is not None:
            if sensitivity <= 33:
                bark_detection_sensitivity = "low"
            elif sensitivity <= 66:
                bark_detection_sensitivity = "normal"
            else:
                bark_detection_sensitivity = "high"
    except Exception:
        bark_detection_enabled = None
        bark_detection_sensitivity = None
    camData["bark_detection_enabled"] = bark_detection_enabled
    camData["bark_detection_sensitivity"] = bark_detection_sensitivity

    try:
        meowDetectionData = data["getMeowDetectionConfig"][0]["meow_detection"][
            "detection"
        ]
        meow_detection_enabled = meowDetectionData["enabled"]
        meow_detection_sensitivity = None

        sensitivity = tryParseInt(meowDetectionData["sensitivity"])
        if sensitivity is not None:
            if sensitivity <= 33:
                meow_detection_sensitivity = "low"
            elif sensitivity <= 66:
                meow_detection_sensitivity = "normal"
            else:
                meow_detection_sensitivity = "high"
    except Exception:
        meow_detection_enabled = None
        meow_detection_sensitivity = None
    camData["meow_detection_enabled"] = meow_detection_enabled
    camData["meow_detection_sensitivity"] = meow_detection_sensitivity

    try:
        glassDetectionData = data["getGlassDetectionConfig"][0]["glass_detection"][
            "detection"
        ]
        glass_detection_enabled = glassDetectionData["enabled"]
        glass_detection_sensitivity = None

        sensitivity = tryParseInt(glassDetectionData["sensitivity"])
        if sensitivity is not None:
            if sensitivity <= 33:
                glass_detection_sensitivity = "low"
            elif sensitivity <= 66:
                glass_detection_sensitivity = "normal"
            else:
                glass_detection_sensitivity = "high"
    except Exception:
        glass_detection_enabled = None
        glass_detection_sensitivity = None
    camData["glass_detection_enabled"] = glass_detection_enabled
    camData["glass_detection_sensitivity"] = glass_detection_sensitivity

    try:
        tamperDetectionData = data["getTamperDetectionConfig"][0]["tamper_detection"][
            "tamper_det"
        ]
        if chInfo is None:
            tamperDetectionData = {"1": tamperDetectionData}
        tamper_detection_enabled = {}
        tamper_detection_sensitivity = {}
        for key, detectionData in tamperDetectionData.items():
            if not isinstance(detectionData, dict):
                continue
            key = str(key)
            tamper_detection_enabled[key] = detectionData.get("enabled")
            sensitivity = detectionData.get("sensitivity")
            if sensitivity is None:
                tamper_detection_sensitivity[key] = None
            elif sensitivity == "medium":
                tamper_detection_sensitivity[key] = "normal"
            else:
                tamper_detection_sensitivity[key] = sensitivity
        if not tamper_detection_enabled:
            tamper_detection_enabled = None
        if not tamper_detection_sensitivity:
            tamper_detection_sensitivity = None
    except Exception:
        tamper_detection_enabled = None
        tamper_detection_sensitivity = None
    camData["tamper_detection_enabled"] = tamper_detection_enabled
    camData["tamper_detection_sensitivity"] = tamper_detection_sensitivity

    try:
        presets = {
            id: data["getPresetConfig"][0]["preset"]["preset"]["name"][key]
            for key, id in enumerate(
                data["getPresetConfig"][0]["preset"]["preset"]["id"]
            )
        }
    except Exception:
        presets = False

    try:
        privacy_mode = data["getLensMaskConfig"][0]["lens_mask"]["lens_mask_info"][
            "enabled"
        ]
    except Exception:
        privacy_mode = None
    camData["privacy_mode"] = privacy_mode

    try:
        notifications = data["getMsgPushConfig"][0]["msg_push"]["chn1_msg_push_info"][
            "notification_enabled"
        ]
    except Exception:
        notifications = None
    camData["notifications"] = notifications

    try:
        rich_notifications = data["getMsgPushConfig"][0]["msg_push"][
            "chn1_msg_push_info"
        ]["rich_notification_enabled"]
    except Exception:
        rich_notifications = None
    camData["rich_notifications"] = rich_notifications

    ldc_switch = getLdcImageSection(data.get("getLdc"), "switch")
    ldc_common = getLdcImageSection(data.get("getLdc"), "common")

    try:
        lens_distrotion_correction = extractFieldByChannel(ldc_switch, "ldc")
    except Exception:
        lens_distrotion_correction = None
    camData["lens_distrotion_correction"] = lens_distrotion_correction

    try:
        ldcStyle = extractFieldByChannel(ldc_common, "style")
    except Exception:
        ldcStyle = None
    camData["ldcStyle"] = ldcStyle

    try:
        light_frequency_mode = extractFieldByChannel(ldc_common, "light_freq_mode")
    except Exception:
        light_frequency_mode = None

    if light_frequency_mode is None:
        try:
            light_frequency_mode = extractFieldByChannel(
                data["getLightFrequencyInfo"][0]["image"]["common"], "light_freq_mode"
            )
        except Exception:
            light_frequency_mode = None
    camData["light_frequency_mode"] = light_frequency_mode

    try:
        night_vision_mode = extractFieldByChannel(
            data["getNightVisionModeConfig"][0]["image"]["switch"],
            "night_vision_mode",
        )
    except Exception:
        night_vision_mode = None
    camData["night_vision_mode"] = night_vision_mode

    try:
        diagnose_mode = data["getDiagnoseMode"][0]["system"]["sys"]
    except Exception:
        diagnose_mode = None
    camData["diagnose_mode"] = diagnose_mode

    try:
        cover_config = data["getCoverConfig"][0]["cover"]["cover"]
    except Exception:
        cover_config = None
    camData["cover_config"] = cover_config

    try:
        smart_track_config = data["getSmartTrackConfig"][0]["smart_track"][
            "smart_track_info"
        ]
    except Exception:
        smart_track_config = None
    camData["smart_track_config"] = smart_track_config

    try:
        network_ip_info = data["getDeviceIpAddress"][0]
    except Exception:
        network_ip_info = None
    camData["network_ip_info"] = network_ip_info

    try:
        night_vision_capability = data["getNightVisionCapability"][0][
            "image_capability"
        ]["supplement_lamp"]["night_vision_mode_range"]
    except Exception:
        night_vision_capability = None
    camData["night_vision_capability"] = night_vision_capability

    try:
        night_vision_mode_switching = extractFieldByChannel(ldc_common, "inf_type")
    except Exception:
        night_vision_mode_switching = None
    camData["night_vision_mode_switching"] = night_vision_mode_switching

    if night_vision_mode_switching is None:
        try:
            night_vision_mode_switching = extractFieldByChannel(
                data["getLightFrequencyInfo"][0]["image"]["common"], "inf_type"
            )
        except Exception:
            night_vision_mode_switching = None
        camData["night_vision_mode_switching"] = night_vision_mode_switching

    try:
        force_white_lamp_state = extractFieldByChannel(ldc_switch, "force_wtl_state")
    except Exception:
        force_white_lamp_state = None
    camData["force_white_lamp_state"] = force_white_lamp_state

    try:
        smartwtl_digital_level = extractFieldByChannel(
            ldc_common, "smartwtl_digital_level"
        )
    except Exception:
        smartwtl_digital_level = None
    camData["smartwtl_digital_level"] = smartwtl_digital_level

    try:
        flood_light_config = data["getFloodlightConfig"][0]["floodlight"]["config"]
    except Exception:
        flood_light_config = None
    camData["flood_light_config"] = flood_light_config

    try:
        flood_light_status = data["getFloodlightStatus"][0]["status"]
    except Exception:
        flood_light_status = None
    camData["flood_light_status"] = flood_light_status

    try:
        flood_light_capability = data["getFloodlightCapability"][0]["floodlight"][
            "capability"
        ]
    except Exception:
        flood_light_capability = None
    camData["flood_light_capability"] = flood_light_capability

    try:
        flip_type = extractFieldByChannel(ldc_switch, "flip_type")
        if isinstance(flip_type, dict):
            flip = {
                key: ("on" if value == "center" else "off")
                for key, value in flip_type.items()
            }
        elif flip_type is None:
            flip = None
        else:
            flip = "on" if flip_type == "center" else "off"
    except Exception:
        flip = None

    if flip is None:
        try:
            rotation_image = data["getRotationStatus"][0].get("image", {})
            rotation_switch = rotation_image.get("switch_chn") or rotation_image.get(
                "switch"
            )
            rotation_flip = extractFieldByChannel(rotation_switch, "flip_type")
            if isinstance(rotation_flip, dict):
                flip = {
                    key: ("on" if value == "center" else "off")
                    for key, value in rotation_flip.items()
                }
            elif rotation_flip is None:
                flip = None
            else:
                flip = "on" if rotation_flip == "center" else "off"
        except Exception:
            flip = None
    camData["flip"] = flip

    hubSiren = False
    alarmConfig = None
    alarmStatus = False
    alarmSirenTypeList = []
    if controller.isKLAP is False:
        try:
            if data["getSirenConfig"][0] != False:
                hubSiren = True
                sirenData = data["getSirenConfig"][0]
                alarmConfig = {
                    "typeOfAlarm": "getSirenConfig",
                    "siren_type": sirenData["siren_type"],
                    "siren_volume": sirenData["volume"],
                    "siren_duration": sirenData["duration"],
                }
        except Exception as err:
            LOGGER.error(f"getSirenConfig unexpected error {err=}, {type(err)=}")

    if controller.isKLAP is False:
        try:
            if not hubSiren and data["getAlarmConfig"][0] != False:
                alarmData = data["getAlarmConfig"][0]
                alarmConfig = {
                    "typeOfAlarm": "getAlarmConfig",
                    "mode": alarmData["alarm_mode"],
                    "automatic": alarmData["enabled"],
                }
                if "light_type" in alarmData:
                    alarmConfig["light_type"] = alarmData["light_type"]
                if "siren_type" in alarmData:
                    alarmConfig["siren_type"] = alarmData["siren_type"]
                if "siren_duration" in alarmData:
                    alarmConfig["siren_duration"] = alarmData["siren_duration"]
                if "alarm_duration" in alarmData:
                    alarmConfig["alarm_duration"] = alarmData["alarm_duration"]
                if "siren_volume" in alarmData:
                    alarmConfig["siren_volume"] = alarmData["siren_volume"]
                if "alarm_volume" in alarmData:
                    alarmConfig["alarm_volume"] = alarmData["alarm_volume"]

        except Exception as err:
            LOGGER.error(f"getAlarmConfig unexpected error {err=}, {type(err)=}")

    if controller.isKLAP is False:
        try:
            for alertConfig in data["getAlertConfig"]:
                alertConfigMsgAlarm = (
                    alertConfig.get("msg_alarm")
                    if isinstance(alertConfig, dict)
                    else None
                )
                alarmData = (
                    alertConfigMsgAlarm.get("chn1_msg_alarm_info")
                    if isinstance(alertConfigMsgAlarm, dict)
                    else None
                )
                if alarmConfig is None and isinstance(alarmData, dict):
                    alarmConfig = {
                        "typeOfAlarm": "getAlertConfig",
                        "mode": alarmData["alarm_mode"],
                        "automatic": alarmData["enabled"],
                        "alert_config": alarmData,
                    }
                    if "light_type" in alarmData:
                        alarmConfig["light_type"] = alarmData["light_type"]
                    if "siren_type" in alarmData:
                        alarmConfig["siren_type"] = alarmData["siren_type"]
                    if "alarm_type" in alarmData:
                        alarmConfig["siren_type"] = alarmData["alarm_type"]
                    if "siren_duration" in alarmData:
                        alarmConfig["siren_duration"] = alarmData["siren_duration"]
                    if "alarm_duration" in alarmData:
                        alarmConfig["alarm_duration"] = alarmData["alarm_duration"]
                    if "siren_volume" in alarmData:
                        alarmConfig["siren_volume"] = alarmData["siren_volume"]
                    if "alarm_volume" in alarmData:
                        alarmConfig["alarm_volume"] = alarmData["alarm_volume"]
                    break
        except Exception as err:
            LOGGER.error(f"getAlertConfig unexpected error {err=}, {type(err)=}")

    if controller.isKLAP is False:
        try:
            lastAlarmInfo = data["getLastAlarmInfo"][0]
            lastAlarmInfoMsgAlarm = (
                lastAlarmInfo.get("msg_alarm")
                if isinstance(lastAlarmInfo, dict)
                else None
            )
            alarmData = (
                lastAlarmInfoMsgAlarm.get("chn1_msg_alarm_info")
                if isinstance(lastAlarmInfoMsgAlarm, dict)
                else None
            )
            if alarmConfig is None and isinstance(alarmData, dict):
                alarmConfig = {
                    "typeOfAlarm": "getAlarm",
                    "mode": alarmData["alarm_mode"],
                    "automatic": alarmData["enabled"],
                }
                if "light_type" in alarmData:
                    alarmConfig["light_type"] = alarmData["light_type"]
                if "siren_type" in alarmData:
                    alarmConfig["siren_type"] = alarmData["siren_type"]
                if "alarm_type" in alarmData:
                    alarmConfig["siren_type"] = alarmData["alarm_type"]
                if "siren_duration" in alarmData:
                    alarmConfig["siren_duration"] = alarmData["siren_duration"]
                if "alarm_duration" in alarmData:
                    alarmConfig["alarm_duration"] = alarmData["alarm_duration"]
                if "siren_volume" in alarmData:
                    alarmConfig["siren_volume"] = alarmData["siren_volume"]
                if "alarm_volume" in alarmData:
                    alarmConfig["alarm_volume"] = alarmData["alarm_volume"]
        except Exception as err:
            LOGGER.error(f"getLastAlarmInfo unexpected error {err=}, {type(err)=}")

    if controller.isKLAP is False:
        try:
            if (
                data["getSirenStatus"][0] is not False
                and "status" in data["getSirenStatus"][0]
            ):
                alarmStatus = data["getSirenStatus"][0]["status"]
        except Exception as err:
            LOGGER.error(f"getSirenStatus unexpected error {err=}, {type(err)=}")

    if controller.isKLAP is False:
        if alarmConfig is not None:
            try:
                if (
                    data["getSirenTypeList"][0] is not False
                    and "siren_type_list" in data["getSirenTypeList"][0]
                ):
                    alarmSirenTypeList = data["getSirenTypeList"][0]["siren_type_list"]
            except Exception as err:
                LOGGER.error(f"getSirenTypeList unexpected error {err=}, {type(err)=}")

    if controller.isKLAP is False:
        if len(alarmSirenTypeList) == 0:
            try:
                if (
                    data["getAlertTypeList"][0] is not False
                    and "msg_alarm" in data["getAlertTypeList"][0]
                    and "alert_type" in data["getAlertTypeList"][0]["msg_alarm"]
                    and "alert_type_list"
                    in data["getAlertTypeList"][0]["msg_alarm"]["alert_type"]
                ):
                    alarmSirenTypeList = data["getAlertTypeList"][0]["msg_alarm"][
                        "alert_type"
                    ]["alert_type_list"]
            except Exception as err:
                LOGGER.error(f"getSirenTypeList unexpected error {err=}, {type(err)=}")

    if len(alarmSirenTypeList) == 0:
        # Some cameras have hardcoded 0 and 1 values (Siren, Tone)
        alarmSirenTypeList.append("Siren")
        alarmSirenTypeList.append("Tone")

    alarm_user_sounds = None
    try:
        for alertConfig in data["getAlertConfig"]:
            if (
                alertConfig is not False
                and "msg_alarm" in alertConfig
                and "usr_def_audio" in alertConfig["msg_alarm"]
                and (alarm_user_sounds is None or len(alarm_user_sounds) == 0)
            ):
                alarm_user_sounds = []
                for alarm_sound in alertConfig["msg_alarm"]["usr_def_audio"]:
                    first_key = next(iter(alarm_sound))
                    first_value = alarm_sound[first_key]
                    alarm_user_sounds.append(first_value)
    except Exception:
        alarm_user_sounds = None

    alarm_user_start_id = None
    try:
        for alertConfig in data["getAlertConfig"]:
            if (
                alertConfig is not False
                and "msg_alarm" in alertConfig
                and "capability" in alertConfig["msg_alarm"]
                and "usr_def_start_file_id" in alertConfig["msg_alarm"]["capability"]
                and alarm_user_start_id is None
            ):
                alarm_user_start_id = alertConfig["msg_alarm"]["capability"][
                    "usr_def_start_file_id"
                ]
    except Exception:
        alarm_user_start_id = None
    camData["alarm_user_start_id"] = alarm_user_start_id
    camData["alarm_user_sounds"] = alarm_user_sounds
    camData["alarm_config"] = alarmConfig
    camData["alarm_status"] = alarmStatus
    camData["alarm_is_hubSiren"] = hubSiren
    camData["alarm_siren_type_list"] = alarmSirenTypeList

    try:
        if (
            "image_capability" in data["getNightVisionCapability"][0]
            and "supplement_lamp"
            in data["getNightVisionCapability"][0]["image_capability"]
        ):
            nightVisionCapability = data["getNightVisionCapability"][0][
                "image_capability"
            ]["supplement_lamp"]
    except Exception:
        nightVisionCapability = None
    camData["nightVisionCapability"] = nightVisionCapability

    try:
        led = data["getLedStatus"][0]["led"]["config"]["enabled"]
    except Exception:
        led = None

    if led is None:
        led = "on" if data["get_device_info"][0]["led_off"] == 0 else "off"
    camData["led"] = led

    # todo rest
    try:
        auto_track = data["getTargetTrackConfig"][0]["target_track"][
            "target_track_info"
        ]["enabled"]
    except Exception:
        auto_track = None
    camData["auto_track"] = auto_track

    if presets:
        camData["presets"] = presets
    else:
        camData["presets"] = {}

    try:
        patrolStatus = data["getPatrolAction"][0]["patrol"]["patrol"]["action"]
    except Exception:
        patrolStatus = None
    camData["patrol_status"] = patrolStatus

    try:
        firmwareUpdateStatus = data["getFirmwareUpdateStatus"][0]["cloud_config"]
    except Exception:
        firmwareUpdateStatus = None
    camData["firmwareUpdateStatus"] = firmwareUpdateStatus

    try:
        childDevices = data["getChildDeviceList"][0]
    except Exception:
        childDevices = None
    if childDevices:
        for childDevice in childDevices.get("child_device_list", []):
            validateDeviceID(childDevice["device_id"])
    camData["childDevices"] = childDevices

    try:
        whitelampConfigForceTime = extractFieldByChannel(
            data["getWhitelampConfig"][0]["image"]["switch"], "wtl_force_time"
        )
    except Exception:
        whitelampConfigForceTime = None
    camData["whitelampConfigForceTime"] = whitelampConfigForceTime

    try:
        whitelampConfigIntensity = extractFieldByChannel(
            data["getWhitelampConfig"][0]["image"]["switch"], "wtl_intensity_level"
        )
    except Exception:
        whitelampConfigIntensity = None
    camData["whitelampConfigIntensity"] = whitelampConfigIntensity

    # Tapo's brightness screen uses this capability, or five legacy levels.
    try:
        whitelampConfigIntensityMax = int(
            data["getWhitelampCapability"][0]["image_capability"]["white_lamp"][
                "wtl_intensity_range"
            ]
        )
        if whitelampConfigIntensityMax < 1:
            raise ValueError("Invalid spotlight intensity maximum")
    except (KeyError, IndexError, TypeError, ValueError):
        whitelampConfigIntensityMax = 5
    camData["whitelampConfigIntensityMax"] = whitelampConfigIntensityMax

    try:
        whitelampStatus = data["getWhitelampStatus"][0]["status"]
    except Exception:
        whitelampStatus = None
    camData["whitelampStatus"] = whitelampStatus

    try:
        nightlight_status = data["getNightlightStatus"][0]
        if nightlight_status["state"] not in ("on", "off"):
            raise ValueError("Invalid nightlight state")
        intensity = int(nightlight_status["intensity"])
        if not 0 <= intensity <= 100:
            raise ValueError("Invalid nightlight intensity")
        nightlight_status = {**nightlight_status, "intensity": intensity}
    except (KeyError, IndexError, TypeError, ValueError):
        nightlight_status = None
    camData["nightlight_status"] = nightlight_status

    try:
        music_config = data["getMusicConfig"][0]
        if music_config["play_state"] not in ("Playing", "Pause"):
            LOGGER.warning(
                f"Invalid music play state: {music_config['play_state']}"
            )
            raise ValueError("Invalid music play state")
        music_config = {
            **music_config,
            "songindex": int(music_config["songindex"]),
            "volume": int(music_config["volume"]),
        }
    except (KeyError, IndexError, TypeError, ValueError):
        music_config = None
    camData["music_config"] = music_config

    try:
        songs = sorted(
            data["getMusicList"][0]["music_list"], key=lambda song: song["index"]
        )
        music_list = [song["music_name"] for song in songs]
    except (KeyError, IndexError, TypeError):
        music_list = None
    camData["music_list"] = music_list

    try:
        sdCardData = []
        for hdd in data["getSdCardStatus"][0]["harddisk_manage"]["hd_info"]:
            sdCardData.append(hdd["hd_info_1"])
    except Exception:
        sdCardData = []
    camData["sdCardData"] = sdCardData

    try:
        recordPlan = data["getRecordPlan"][0]["record_plan"]["chn1_channel"]
    except Exception:
        recordPlan = None
    camData["recordPlan"] = recordPlan

    try:
        microphoneVolume = data["getAudioConfig"][0]["audio_config"]["microphone"][
            "volume"
        ]
    except Exception:
        microphoneVolume = None
    camData["microphoneVolume"] = microphoneVolume

    try:
        microphoneMute = data["getAudioConfig"][0]["audio_config"]["microphone"]["mute"]
    except Exception:
        microphoneMute = None
    camData["microphoneMute"] = microphoneMute

    try:
        microphoneNoiseCancelling = data["getAudioConfig"][0]["audio_config"][
            "microphone"
        ]["noise_cancelling"]
    except Exception:
        microphoneNoiseCancelling = None
    camData["microphoneNoiseCancelling"] = microphoneNoiseCancelling

    try:
        speakerVolume = data["getAudioConfig"][0]["audio_config"]["speaker"]["volume"]
    except Exception:
        speakerVolume = None
    camData["speakerVolume"] = speakerVolume

    try:
        record_audio = (
            data["getAudioConfig"][0]["audio_config"]["record_audio"]["enabled"] == "on"
        )
    except Exception:
        record_audio = None
    camData["record_audio"] = record_audio

    try:
        autoUpgradeEnabled = data["getFirmwareAutoUpgradeConfig"][0]["auto_upgrade"][
            "common"
        ]["enabled"]
    except Exception:
        autoUpgradeEnabled = None
    camData["autoUpgradeEnabled"] = autoUpgradeEnabled

    try:
        rebootConfig = data["getReboot"][0]["timing_reboot"]["reboot"]
    except Exception:
        rebootConfig = None
    camData["rebootConfig"] = rebootConfig
    if isinstance(rebootConfig, dict):
        camData["rebootEnabled"] = rebootConfig.get("enabled")
        camData["rebootTime"] = rebootConfig.get("time")
        camData["rebootDay"] = rebootConfig.get("day")
        camData["rebootRandomRange"] = rebootConfig.get("random_range")
        camData["rebootLastTime"] = rebootConfig.get("last_reboot_time")
    else:
        camData["rebootEnabled"] = None
        camData["rebootTime"] = None
        camData["rebootDay"] = None
        camData["rebootRandomRange"] = None
        camData["rebootLastTime"] = None

    try:
        connectionInformation = data["getConnectionType"][0]
    except Exception:
        connectionInformation = None

    if connectionInformation is None:
        connectionInformation = {}
        try:
            connectionInformation["ssid"] = base64.b64decode(
                data["get_device_info"][0]["ssid"]
            ).decode("utf-8")
        except Exception:
            pass
        try:
            connectionInformation["rssiValue"] = data["get_device_info"][0]["rssi"]

        except Exception:
            pass
    camData["connectionInformation"] = connectionInformation

    try:
        videoCapability = data["getVideoCapability"][0]
    except Exception:
        videoCapability = None
    camData["videoCapability"] = videoCapability

    try:
        allChnInfo = data["getAllChnInfo"][0]
    except Exception:
        allChnInfo = None
    camData["allChnInfo"] = allChnInfo

    try:
        dualCamCapability = data["getDualCamCapability"][0]
    except Exception:
        dualCamCapability = None
    camData["dualCamCapability"] = dualCamCapability

    try:
        videoQualities = data["getVideoQualities"][0]
    except Exception:
        videoQualities = None
    camData["videoQualities"] = videoQualities

    camData["updated"] = datetime.datetime.utcnow().timestamp()

    try:
        chimeAlarmConfigurations = {}
        count = 0
        for chimeAlarmConfiguration in data["get_chime_alarm_configure"]:
            chimeAlarmConfigurations[data["get_pair_list"][0]["mac_list"][count]] = (
                chimeAlarmConfiguration
            )
            count += 1
    except Exception:
        chimeAlarmConfigurations = None
    camData["chimeAlarmConfigurations"] = chimeAlarmConfigurations

    try:
        supportAlarmTypeList = data["get_support_alarm_type_list"][0]
    except Exception:
        supportAlarmTypeList = None
    camData["supportAlarmTypeList"] = supportAlarmTypeList

    try:
        if isinstance(data["getQuickRespList"], list):
            camData["quick_response"] = data["getQuickRespList"][0]["quick_response"][
                "quick_resp_audio"
            ]
        elif isinstance(data["getQuickRespList"], dict):
            camData["quick_response"] = data["getQuickRespList"]["quick_resp_audio"]
        else:
            LOGGER.warning("Quick response data is not in expected format")
    except Exception:
        camData["quick_response"] = None

    try:
        dualLinkageTargetSetting = data["readLinkageTargetSetting"][0][
            "dual_cam_linkage"
        ]
    except Exception:
        dualLinkageTargetSetting = None
    camData["dualLinkageTargetSetting"] = dualLinkageTargetSetting

    try:
        dualLinkageCapability = data["getLinkageTargetCapability"][0][
            "dual_cam_linkage"
        ]["linkage_target_capability"]
    except Exception:
        dualLinkageCapability = None
    camData["dualLinkageCapability"] = dualLinkageCapability

    try:
        dualCamLinkageEnabled = data["getDualCamLinkage"][0]["dual_cam_linkage"][
            "linkage_state"
        ]["enabled"]
        dualCamLinkageType = data["getDualCamLinkage"][0]["dual_cam_linkage"][
            "linkage_state"
        ]["linkage_type"]
    except Exception:
        dualCamLinkageEnabled = None
        dualCamLinkageType = None
    camData["dualCamLinkageEnabled"] = dualCamLinkageEnabled
    camData["dualCamLinkageType"] = dualCamLinkageType

    LOGGER.debug("getCamData - done")
    LOGGER.debug("Processed update data:")
    LOGGER.debug(camData)
    return camData


def convert_to_timestamp(date_string):
    date_format = "%Y%m%d"
    try:
        date = datetime.datetime.strptime(date_string, date_format)
        timestamp = datetime.datetime.timestamp(date)
        return int(timestamp)
    except ValueError:
        raise Exception(
            "Invalid date format. Please provide a date in the format 'YYYYMMDD'."
        )


async def update_listener(hass, entry):
    """Handle options update."""
    entryData = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if not entryData or entryData.get("unloading"):
        return
    mediaOptions = {
        MEDIA_SYNC_COLD_STORAGE_PATH: entry.data.get(MEDIA_SYNC_COLD_STORAGE_PATH, ""),
        MEDIA_THUMBNAIL_CACHE: entry.data.get(MEDIA_THUMBNAIL_CACHE, False),
        MEDIA_THUMBNAIL_PRELOAD: entry.data.get(MEDIA_THUMBNAIL_PRELOAD, True),
    }
    if (
        entryData["mediaOptions"] != mediaOptions
        or entryData[CONF_RTSP_TRANSPORT] != entry.data.get(CONF_RTSP_TRANSPORT)
        or entryData["custom_stream_links"] != get_custom_stream_links(entry.data)
    ):
        await hass.config_entries.async_reload(entry.entry_id)
        return
    host = entry.data.get(CONF_IP_ADDRESS)
    controlPort = entry.data.get(CONTROL_PORT)
    username = entry.data.get(CONF_USERNAME)
    password = entry.data.get(CONF_PASSWORD)
    cloud_password = entry.data.get(CLOUD_PASSWORD)
    try:
        newUUID = hashlib.md5(
            (str(host) + str(username) + str(password) + str(cloud_password)).encode()
        ).hexdigest()
        # only update controller if auth data changed
        if newUUID != hass.data[DOMAIN][entry.entry_id]["uuid"]:
            hass.data[DOMAIN][entry.entry_id]["uuid"] = newUUID
            if (
                hass.data[DOMAIN][entry.entry_id]["controller"]
                in hass.data[DOMAIN][entry.entry_id]["allControllers"]
            ):
                hass.data[DOMAIN][entry.entry_id]["allControllers"].remove(
                    hass.data[DOMAIN][entry.entry_id]["controller"]
                )
            if cloud_password != "":
                tapoController = await hass.async_add_executor_job(
                    registerController,
                    host,
                    controlPort,
                    "admin",
                    cloud_password,
                    "",
                    "",
                    None,
                    None,
                    hass,
                )
            else:
                tapoController = await hass.async_add_executor_job(
                    registerController,
                    host,
                    controlPort,
                    username,
                    password,
                    "",
                    "",
                    None,
                    None,
                    hass,
                )
            hass.data[DOMAIN][entry.entry_id]["usingCloudPassword"] = (
                cloud_password != ""
            )
            hass.data[DOMAIN][entry.entry_id]["controller"] = tapoController
            hass.data[DOMAIN][entry.entry_id]["allControllers"].append(tapoController)
            for childDevice in hass.data[DOMAIN][entry.entry_id]["childDevices"]:
                childDevice["controller"].transport = tapoController.transport
    except Exception:
        LOGGER.error(
            "Authentication to Tapo camera failed."
            + " Please restart the camera and try again."
        )

    for entity in hass.data[DOMAIN][entry.entry_id]["entities"]:
        if "_host" in entity:
            entity._host = host
        if "_username" in entity:
            entity._username = username
        if "_password" in entity:
            entity._password = password
    # Ensure media sync settings (hours/enable) propagate immediately.
    if DOMAIN in hass.data and entry.entry_id in hass.data[DOMAIN]:
        now_ts = datetime.datetime.utcnow().timestamp()
        entry_data = hass.data[DOMAIN][entry.entry_id]
        devices = [entry_data]
        if entry_data.get("isParent"):
            devices.extend(entry_data.get("childDevices", []))
        for device in devices:
            device["lastMediaSyncActivity"] = now_ts
            if not device.get(ENABLE_MEDIA_SYNC):
                device["downloadProgress"] = "Disabled"
            hass.async_create_task(
                async_update_sync_sensors(hass, entry.entry_id, device)
            )
        await hass.data[DOMAIN][entry.entry_id]["coordinator"].async_request_refresh()


async def getLatestFirmwareVersion(hass, config_entry, entry, controller):
    entry["lastFirmwareCheck"] = datetime.datetime.utcnow().timestamp()
    try:
        updateInfo = await hass.async_add_executor_job(controller.isUpdateAvailable)
        if (
            "version"
            in updateInfo["result"]["responses"][1]["result"]["cloud_config"][
                "upgrade_info"
            ]
        ):
            updateInfo = updateInfo["result"]["responses"][1]["result"]["cloud_config"][
                "upgrade_info"
            ]
        else:
            updateInfo = False
    except Exception:
        updateInfo = False
    return updateInfo


async def syncTime(hass, entry_id):
    entry_data = hass.data[DOMAIN][entry_id]
    device_mgmt = entry_data["onvifManagement"]
    if device_mgmt:
        LOGGER.debug(
            "Syncing time for "
            + entry_data["name"]
            + ", timezone offset is "
            + str(entry_data["timezoneOffset"])
            + "..."
        )
        isDST = dt_util.now().dst() != datetime.timedelta(0)

        timeSyncDST = int(entry_data[TIME_SYNC_DST])
        timeSyncNDST = int(entry_data[TIME_SYNC_NDST])

        LOGGER.debug("Is DST: " + str(isDST))
        LOGGER.debug("DST offset: " + str(timeSyncDST))
        LOGGER.debug("Non DST offset: " + str(timeSyncNDST))
        now = dt_util.utcnow()

        LOGGER.debug("UTC Home Assistant time: " + str(now))
        LOGGER.debug("Local Home Assistant time: " + str(dt_util.as_local(now)))

        adjustment_hours = timeSyncDST if isDST else timeSyncNDST
        adjusted_time = now + datetime.timedelta(hours=adjustment_hours)

        time_params = device_mgmt.create_type("SetSystemDateAndTime")
        time_params.DateTimeType = "Manual"
        time_params.DaylightSavings = isDST
        time_params.UTCDateTime = {
            "Date": {
                "Year": adjusted_time.year,
                "Month": adjusted_time.month,
                "Day": adjusted_time.day,
            },
            "Time": {
                "Hour": adjusted_time.hour,
                "Minute": adjusted_time.minute,
                "Second": adjusted_time.second,
            },
        }
        LOGGER.debug("Sending time parameters to " + entry_data["name"] + ":")
        LOGGER.debug(time_params)
        await device_mgmt.SetSystemDateAndTime(time_params)
        LOGGER.debug(
            "Finished synchronizing time successfully. Setting last time sync to: "
            + str(now)
        )
        entry_data["lastTimeSync"] = now.timestamp()
    else:
        LOGGER.warning(
            "Onvif has not been initialized yet, unable to synchronize time."
        )


async def setupOnvif(hass, entry, entry_data, motion_sensor):
    """Share one ONVIF setup task per loaded entry."""
    if entry_data.get("unloading") or (
        entry_data["eventsDevice"] and (entry_data["eventsSetup"] or not motion_sensor)
    ):
        return

    task = entry_data.get("onvifSetupTask")
    if task is None or task.done():
        task = entry.async_create_background_task(
            hass,
            _async_setup_onvif(hass, entry, entry_data, motion_sensor),
            "tapo_onvif_setup",
        )
        entry_data["onvifSetupTask"] = task
    await asyncio.shield(task)


async def _async_setup_onvif(hass, entry, entry_data, motion_sensor):
    if not entry_data["eventsDevice"]:
        await initOnvifEvents(hass, entry, entry_data)
    if not entry_data["eventsDevice"] or not motion_sensor:
        return

    if not entry_data["events"]:
        device = entry_data["eventsDevice"]
        events = TapoEventManager(hass, device, entry, entry_data["name"])
        device.pullpoint_result = events.async_pullpoint_result
        entry_data["events"] = events
        await events.async_discover_event_properties()
        async_dispatcher_send(hass, SIGNAL_ONVIF_EVENTS.format(entry.entry_id))
    entry_data["eventsSetup"] = await setupEvents(hass, entry, entry_data)


async def async_stop_onvif(entry_data):
    """Cancel discovery and stop the subscription before closing its client."""
    entry_data["unloading"] = True
    if (task := entry_data.pop("onvifSetupTask", None)) and not task.done():
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    events = entry_data.get("events")
    device = entry_data.get("eventsDevice")
    entry_data.update(
        events=False, eventsDevice=False, onvifManagement=False, eventsSetup=False
    )
    try:
        if events:
            async with asyncio.timeout(3):
                await events.async_stop()
    except (TimeoutError, ClientError, ONVIFError, Fault, TransportError) as err:
        LOGGER.debug("Error stopping the ONVIF subscription: %s", type(err).__name__)
    finally:
        if device:
            await device.close()


async def setupEvents(hass, config_entry, entry_data):
    if not (events := entry_data["events"]):
        return False
    if events.started:
        return True

    transport = config_entry.data.get(CONF_ONVIF_TRANSPORT, ONVIF_TRANSPORT_AUTO)
    webhook_url_error = (
        None if transport == ONVIF_TRANSPORT_PULLPOINT else _onvif_webhook_url_error(hass)
    )
    entry_data["onvifWebhookUrlError"] = webhook_url_error
    use_webhooks = transport != ONVIF_TRANSPORT_PULLPOINT and webhook_url_error is None
    host = config_entry.data.get(CONF_IP_ADDRESS)
    try:
        capabilities = await entry_data["eventsDevice"].get_capabilities() or {}
    except (TimeoutError, ClientError, ONVIFError, Fault, TransportError) as err:
        LOGGER.debug(
            "Could not read ONVIF capabilities for %s: %s", host, type(err).__name__
        )
        capabilities = {}
    event_capabilities = capabilities.get("Events") or {}
    entry_data["onvifEventCapabilities"] = {
        key: value
        for key, value in event_capabilities.items()
        if isinstance(value, bool)
    }
    use_pullpoint = (
        transport != ONVIF_TRANSPORT_WEBHOOKS
        and event_capabilities.get("WSPullPointSupport") is not False
    )
    started = False
    error = "subscription_unavailable"
    if not use_pullpoint and not use_webhooks:
        error = webhook_url_error or "pullpoint_unsupported"
    else:
        LOGGER.debug(
            "Starting ONVIF events for %s: mode=%s, pullpoint=%s, webhooks=%s.",
            host,
            transport,
            use_pullpoint,
            use_webhooks,
        )
        try:
            started = await events.async_start(use_pullpoint, use_webhooks)
        except Exception as err:
            LOGGER.debug("Unable to start ONVIF events for %s.", host, exc_info=True)
            error = f"starting event subscriptions: {type(err).__name__}"

    if not started:
        # Core leaves failed subscriptions in FAILED until they are stopped.
        await events.async_stop()
        events.async_mark_events_stale()
        entry_data["onvifError"] = error
        async_dispatcher_send(hass, SIGNAL_ONVIF_EVENTS.format(config_entry.entry_id))
        LOGGER.debug("ONVIF events for %s will be retried during camera updates.", host)
        return False

    entry_data["onvifError"] = None

    def async_update_sensors():
        async_dispatcher_send(hass, SIGNAL_ONVIF_EVENTS.format(config_entry.entry_id))

    config_entry.async_on_unload(events.async_add_listener(async_update_sensors))
    async_update_sensors()
    return True


def build_device_info(attributes: dict) -> DeviceInfo:
    return DeviceInfo(
        identifiers={(DOMAIN, slugify(f"{attributes['mac']}_tapo_control"))},
        connections={("mac", attributes["mac"])},
        name=attributes["device_alias"],
        manufacturer=BRAND,
        model=attributes["device_model"],
        sw_version=attributes["sw_version"],
        hw_version=attributes["hw_version"],
    )


def pytapoFunctionMap(pytapoFunctionName):
    if pytapoFunctionName == "getPrivacyMode":
        return ["getLensMaskConfig"]
    elif pytapoFunctionName == "getNotificationsEnabled":
        return ["getMsgPushConfig"]
    elif pytapoFunctionName == "getBasicInfo":
        return ["getDeviceInfo"]
    elif pytapoFunctionName == "getMotionDetection":
        return ["getDetectionConfig"]
    elif pytapoFunctionName == "getPersonDetection":
        return ["getPersonDetectionConfig"]
    elif pytapoFunctionName == "getVehicleDetection":
        return ["getVehicleDetectionConfig"]
    elif pytapoFunctionName == "getBabyCryDetection":
        return ["getBCDConfig"]
    elif pytapoFunctionName == "getPetDetection":
        return ["getPetDetectionConfig"]
    elif pytapoFunctionName == "getBarkDetection":
        return ["getBarkDetectionConfig"]
    elif pytapoFunctionName == "getMeowDetection":
        return ["getMeowDetectionConfig"]
    elif pytapoFunctionName == "getGlassBreakDetection":
        return ["getGlassDetectionConfig"]
    elif pytapoFunctionName == "getTamperDetection":
        return ["getTamperDetectionConfig"]
    elif pytapoFunctionName == "getLdc":
        return ["getLensDistortionCorrection"]
    elif pytapoFunctionName == "getAlarm":
        return ["getLastAlarmInfo", "getAlarmConfig"]
    elif pytapoFunctionName == "getLED":
        return ["getLedStatus"]
    elif pytapoFunctionName == "getAutoTrackTarget":
        return ["getTargetTrackConfig"]
    elif pytapoFunctionName == "getPresets":
        return ["getPresetConfig"]
    elif pytapoFunctionName == "getCruise":
        return ["getPatrolAction"]
    elif pytapoFunctionName == "getLightFrequencyMode":
        return ["getLightFrequencyInfo", "getLightFrequencyCapability"]
    elif pytapoFunctionName == "getChildDevices":
        return ["getChildDeviceList"]
    elif pytapoFunctionName == "getForceWhitelampState":
        return ["getLdc"]
    elif pytapoFunctionName == "getDayNightMode":
        return ["getLightFrequencyInfo", "getNightVisionModeConfig"]
    elif pytapoFunctionName == "getImageFlipVertical":
        return ["getRotationStatus", "getLdc"]
    elif pytapoFunctionName == "getLensDistortionCorrection":
        return ["getLdc"]
    return [pytapoFunctionName]


def isCacheSupported(check_function, rawData):
    rawFunctions = pytapoFunctionMap(check_function)
    for function in rawFunctions:
        if function in rawData:
            if rawData[function][0]:
                if check_function == "getForceWhitelampState":
                    return ldcHasField(rawData, "switch", "force_wtl_state")
                elif check_function == "getDayNightMode":
                    if (
                        "image" in rawData["getLightFrequencyInfo"][0]
                        and "common" in rawData["getLightFrequencyInfo"][0]["image"]
                    ):
                        common = rawData["getLightFrequencyInfo"][0]["image"]["common"]
                        if isinstance(common, dict) and "inf_type" in common:
                            return True
                        if isinstance(common, dict):
                            for entry in common.values():
                                if isinstance(entry, dict) and "inf_type" in entry:
                                    return True
                    return False
                elif check_function == "getImageFlipVertical":
                    if ldcHasField(rawData, "switch", "flip_type"):
                        return True
                    try:
                        rotation_image = rawData["getRotationStatus"][0].get(
                            "image", {}
                        )
                        rotation_switch = rotation_image.get(
                            "switch_chn"
                        ) or rotation_image.get("switch")
                        if isinstance(rotation_switch, dict):
                            if "flip_type" in rotation_switch:
                                return True
                            for entry in rotation_switch.values():
                                if isinstance(entry, dict) and "flip_type" in entry:
                                    return True
                    except Exception:
                        pass
                    return False
                elif check_function == "getLensDistortionCorrection":
                    return ldcHasField(rawData, "switch", "ldc")
                return True
            else:
                raise Exception(
                    f"Capability {check_function} (mapped to:{function}) cached but not supported."
                )
    return False


async def scheduleAll(hass, device, entry, mediaSync):
    LOGGER.debug("scheduleAll for " + device["name"] + " called.")
    mediaSyncInterval = 60
    if device.get("isRunningOnBattery"):
        mediaSyncInterval = entry.data.get(
            UPDATE_INTERVAL_BATTERY, UPDATE_INTERVAL_BATTERY_DEFAULT
        )

    if device["initialMediaScanDone"] is True:
        if device["mediaSyncScheduled"] is False:
            device["mediaSyncScheduled"] = True
            LOGGER.debug("Scheduling media sync")
            callback = partial(mediaSync, entry=entry, device=device)

            entry.async_on_unload(
                async_track_time_interval(
                    hass,
                    callback,
                    datetime.timedelta(seconds=mediaSyncInterval),
                )
            )
    elif device["initialMediaScanRunning"] is False:
        # Failed scans must not wake the camera on every coordinator update,
        # including when there is no SD card and media sync is disabled.
        now = asyncio.get_running_loop().time()
        lastAttempt = device.get("lastMediaScanAttempt")
        # Back off after scans that could not list every day, up to one hour.
        retryInterval = max(
            mediaSyncInterval,
            min(mediaSyncInterval * 2 ** min(device.get("mediaScanFailures", 0), 6), 3600),
        )
        if lastAttempt is not None and now - lastAttempt < retryInterval:
            return
        device["lastMediaScanAttempt"] = now
        LOGGER.debug("Media scan running")
        device["initialMediaScanRunning"] = True
        entry.async_create_background_task(
            hass, scanMedia(hass, device, entry), "findMedia"
        )


async def scanMedia(hass, device, entry):
    """Scan one device of an entry at a time, a hub's cameras share its session."""
    lock = hass.data[DOMAIN][entry.entry_id].setdefault("mediaScanLock", asyncio.Lock())
    async with lock:
        try:
            recordingsList = await hass.async_add_executor_job(
                device["controller"].getRecordingsList
            )
        except Exception as err:
            device["initialMediaScanRunning"] = False
            device["mediaSyncAvailable"] = False
            enableMediaSync = device[ENABLE_MEDIA_SYNC]
            errMsg = "Unable to retrieve recordings list, will retry at the media polling interval. Do you have an SD card inserted, and is the camera reachable?"
            if enableMediaSync:
                LOGGER.warning(errMsg)
                LOGGER.warning(device["name"] + ": " + str(err))
            else:
                LOGGER.info(errMsg)
                LOGGER.info(device["name"] + ": " + str(err))
            return
        device["mediaSyncAvailable"] = True
        await findMedia(hass, device, entry, recordingsList)


async def check_functionality(entry, hass, cls, check_function):
    try:
        if check_function == "getAlarm":
            alarm_config = entry.get("camData", {}).get("alarm_config")
            if (
                isinstance(alarm_config, dict)
                and alarm_config.get("typeOfAlarm") in ALARM_CONFIG_TYPES
            ):
                LOGGER.debug(
                    f"Found parsed alarm config, creating {cls.__name__}"
                )
                return True

        if isCacheSupported(check_function, entry["camData"]["raw"]):
            LOGGER.debug(
                f"Found cached capability {check_function}, creating {cls.__name__}"
            )
            return True
        else:
            if (
                entry["controller"].isKLAP is False
            ):  # no uncached entries for klap devices, so no need to check them
                LOGGER.debug(
                    f"Capability {check_function} not found, querying again..."
                )
                result = await hass.async_add_executor_job(
                    getattr(entry["controller"], check_function)
                )
                LOGGER.debug(result)
                LOGGER.debug(f"Creating {cls.__name__}")
                return True
    except Exception as err:
        LOGGER.info(f"Camera does not support {cls.__name__}: {err}")
        return False
    return False


async def check_and_create(entry, hass, cls, check_function, config_entry):
    if await check_functionality(entry, hass, cls, check_function):
        try:
            return cls(entry, hass, config_entry)
        except Exception as err:
            LOGGER.info(f"Camera does not support {cls.__name__}: {err}")
            return None
    return None
