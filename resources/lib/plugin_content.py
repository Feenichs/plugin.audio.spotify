import contextlib
import datetime
import json
import math
import os
import sys
import time
import urllib.parse
from typing import Any, Callable, Dict, List, Set, Tuple, Union

import xbmc
import xbmcaddon
import xbmcgui
import xbmcplugin
import xbmcvfs

import main_service
import simplecache
import spotify_client
import spotipy
import spotty
import utils
from spotipy import SpotifyException
from spotty_auth import SpottyAuth
from spotty_helper import SpottyHelper
from string_ids import *
from utils import ADDON_ID, PROXY_PORT, log_exception, log_msg, get_chunks

MUSIC_ARTISTS_ICON = "icon_music_artists.png"
MUSIC_TOP_ARTISTS_ICON = "icon_music_top_artists.png"
MUSIC_SONGS_ICON = "icon_music_songs.png"
MUSIC_TOP_TRACKS_ICON = "icon_music_top_tracks.png"
MUSIC_ALBUMS_ICON = "icon_music_albums.png"
MUSIC_PLAYLISTS_ICON = "icon_music_playlists.png"
MUSIC_LIBRARY_ICON = "icon_music_library.png"
MUSIC_SEARCH_ICON = "icon_music_search.png"
MUSIC_EXPLORE_ICON = "icon_music_explore.png"
CLEAR_CACHE_ICON = "icon_clear_cache.png"
# home_data treats add-on images as icons, except "cover_*" ones
LIKED_SONGS_COVER = "cover_liked_songs.png"

Playlist = Dict[str, Union[str, Dict[str, List[Any]]]]

DO_CACHE_LOGGING = False

# Every plugin call needs the current user and the totals of the user's library
# (used as cache checksums). They are kept in window properties, as each
# Spotify request takes time and too many requests get throttled.
CURRENT_USER_PROPERTY = f"{utils.PROPERTY_PREFIX}current-user"
# The user is also kept in a file, so that the first listing after Kodi
# starts needs no request for it. It is renewed when the user signs in.
CURRENT_USER_FILE = os.path.join(utils.ADDON_DATA_PATH, "current_user.json")
LIBRARY_TOTALS_PROPERTY = f"{utils.PROPERTY_PREFIX}library-totals"
LIBRARY_TOTALS_MAX_AGE_SECS = 600
# Spotify throttles requests per app, so even single requests can take
# seconds. The user's playlists are kept for a while, and the content of a
# playlist is validated by the snapshot id from the playlists listing, which
# changes with every modification. Opening a cached playlist thus needs no
# request at all. Own modifications invalidate the caches immediately.
USER_PLAYLISTS_EXPIRATION = datetime.timedelta(minutes=5)
# While requests are throttled, Spotify may return only part of the playlists
# (seen: 33 of 76) or no listing at all. The last complete listing is kept
# longer and used instead, an own modification invalidates it as well.
USER_PLAYLISTS_FALLBACK_EXPIRATION = datetime.timedelta(days=30)

# Playlists are preloaded in the background, the most opened first, so that
# opening them needs no request. Preloading pauses while the user browses and
# between playlists, as its requests are throttled like the user's.
PLAYLIST_USAGE_FILE = os.path.join(utils.ADDON_DATA_PATH, "playlist_usage.json")
LAST_REQUEST_PROPERTY = f"{utils.PROPERTY_PREFIX}last-request"
PRELOAD_PROPERTY = f"{utils.PROPERTY_PREFIX}preload-heartbeat"
# a preload run that did not report for so long has ended (e.g. crashed)
PRELOAD_STALE_SECS = 300
PRELOAD_IDLE_SECS = 20
PRELOAD_PAUSE_SECS = 30
PRELOAD_PAUSE_OWN_CLIENT_ID_SECS = 3

TOP_ITEMS_LIMIT = 50
# Featured playlists and new releases change rarely, but take several requests
BROWSE_CACHE_EXPIRATION = datetime.timedelta(hours=6)
# albums do not change
ALBUM_CACHE_EXPIRATION = datetime.timedelta(days=30)
# Changed by likes, saves and follows done in Kodi, see __library_changed. It is kept
# in the cache database, so it survives a restart of Kodi.
LIBRARY_VERSION_KEY = "spotify.library.version"
LIBRARY_VERSION_EXPIRATION = datetime.timedelta(days=365)
# When Spotify's rate limit is reached, lists with an older copy in the cache show
# that copy at once instead of waiting, and Spotify is not asked again for a while.
RATE_LIMITED_PROPERTY = f"{utils.PROPERTY_PREFIX}rate-limited-until"
PRECACHED_PROPERTY = f"{utils.PROPERTY_PREFIX}precached-items"
# for how long, if Spotify does not say (Retry-After), and at most
RATE_LIMIT_PAUSE_SECS = 30
RATE_LIMIT_MAX_PAUSE_SECS = 3600
# Lists that expire soon keep an extra older copy this long
STALE_COPY_EXPIRATION = datetime.timedelta(days=30)
PLAYLIST_TAIL_LIMIT = 50

# Only these methods may be called via the plugin URL 'action' parameter.
ALLOWED_ACTIONS = frozenset(
    {
        "add_track_to_playlist",
        "artist_top_tracks",
        "authenticate_plugin_request",
        "browse_album",
        "browse_artist_everything",
        "browse_artist_just_albums",
        "browse_artist_just_albums_and_singles",
        "browse_artist_just_appears_on",
        "browse_artist_just_compilations",
        "browse_artist_just_singles",
        "browse_category",
        "browse_followed_artists",
        "browse_main_explore",
        "browse_main_library",
        "browse_new_releases",
        "browse_playlist",
        "browse_playlist_tail",
        "browse_playlists",
        "browse_saved_albums",
        "browse_saved_artists",
        "browse_saved_tracks",
        "browse_top_artists",
        "browse_top_tracks",
        "check_authentication",
        "delete_cache_db",
        "follow_artist",
        "follow_playlist",
        "play_playlist",
        "preload_playlists",
        "refresh_listing",
        "related_artists",
        "remove_album",
        "remove_track",
        "remove_track_from_playlist",
        "save_album",
        "save_track",
        "search",
        "search_albums",
        "search_artists",
        "search_playlists",
        "search_tracks",
        "unfollow_artist",
        "unfollow_playlist",
    }
)


def cache_log(msg) -> None:
    if DO_CACHE_LOGGING:
        log_msg(msg)


def _get_len(items) -> int:
    if not items:
        return 0
    return len(items)


class PluginContent:
    __addon: xbmcaddon.Addon = xbmcaddon.Addon(id=ADDON_ID)
    __win: xbmcgui.Window = xbmcgui.Window(utils.ADDON_WINDOW_ID)
    __addon_icon_path = os.path.join(__addon.getAddonInfo("path"), "resources")
    __action = ""
    __spotty: spotty.Spotty = None
    __spotipy: spotipy.Spotify = None
    __userid = ""
    __username = ""
    __user_country = ""
    __offset = 0
    __playlist_id = ""
    __album_id = ""
    __track_id = ""
    __artist_id = ""
    __artist_name = ""
    __owner_id = ""
    __filter = ""
    __snapshot = ""
    __token = ""
    __limit = 50
    __params = {}
    __base_url = sys.argv[0]
    __addon_handle = int(sys.argv[1])
    __library_version = None
    # full objects fetched with the saved track / album ids in this run
    __fetched_saved_tracks = None
    __fetched_saved_albums = None
    __last_playlist_position = 0

    def __init__(self):
        try:
            # logging.basicConfig(level=logging.DEBUG)

            self.cache: simplecache.SimpleCache = simplecache.SimpleCache(ADDON_ID)

            self.append_artist_to_title: bool = (
                self.__addon.getSetting("appendArtistToTitle") == "true"
            )
            self.default_view_songs: str = self.__addon.getSetting("songDefaultView")
            self.default_view_artists: str = self.__addon.getSetting("artistDefaultView")
            self.default_view_playlists: str = self.__addon.getSetting("playlistDefaultView")
            self.default_view_albums: str = self.__addon.getSetting("albumDefaultView")
            self.default_view_category: str = self.__addon.getSetting("categoryDefaultView")

            self.parse_params()

            # Open the TV interface instead of the main menu, before the
            # (slow) authentication, as the TV interface lists everything
            # through the plugin anyway.
            if self.__action == self.open_home_window.__name__:
                self.open_home_window()
                return
            if not self.__action and self.__should_open_home_window():
                log_msg("Opening the TV interface.")
                xbmcplugin.endOfDirectory(handle=self.__addon_handle, succeeded=False)
                self.open_home_window()
                return

            if self.__action != self.preload_playlists.__name__:
                # preloading waits while the user browses
                self.__win.setProperty(LAST_REQUEST_PROPERTY, str(time.time()))

            self.__spotty: spotty.Spotty = spotty.get_spotty(SpottyHelper())

            self.check_auth_and_refresh_spotipy()

            if self.__action:
                if self.__action not in ALLOWED_ACTIONS:
                    log_msg(f"Ignoring unknown action '{self.__action}'.", xbmc.LOGWARNING)
                    xbmcplugin.endOfDirectory(handle=self.__addon_handle, succeeded=False)
                    return
                log_msg(f"Running action '{self.__action}'.")
                getattr(self, self.__action)()
            else:
                log_msg("Browsing main and setting up precache library.")
                self.__browse_main()
                self.__precache_library()

        except Exception as exc:
            log_exception(exc, "PluginContent init error")
            xbmcplugin.endOfDirectory(handle=self.__addon_handle)

    def __should_open_home_window(self) -> bool:
        # Only when the add-on is opened in a media window. Widgets, JSON-RPC
        # requests and the classic menu of the TV interface get the main menu.
        return (
            "classic" not in self.__params
            and self.__addon_handle != -1
            and self.__addon.getSetting("home_window_on_start") != "false"
            and xbmc.getCondVisibility("Window.IsMedia")
        )

    @staticmethod
    def open_home_window() -> None:
        # Brings the TV interface to the front if it is still running.
        xbmc.executebuiltin(f"RunScript({ADDON_ID},home)")

    def check_authentication(self) -> None:
        # Nothing to do: the plugin signs in on start if not yet authenticated.
        pass

    def check_auth_and_refresh_spotipy(self):
        auth_token: str = utils.get_cached_auth_token()
        if auth_token:
            log_msg(f"Got cached auth_token.")
            try_authenticate = False
            try:
                self.init_spotipy(auth_token)
            except SpotifyException as exc:
                log_exception(exc, f"HTTPError init_spotipy error: http_status = {exc.http_status}")
                if exc.http_status == 401:
                    try_authenticate = True
            except Exception as exc:
                log_exception(exc, "PluginContent init_spotipy error")
            if not try_authenticate:
                return

        log_msg(f"Cold not get valid cached auth_token. Attempting to authenticate.")
        self.authenticate_plugin_after_login_failure()

    def refresh_spotipy(self):
        auth_token: str = utils.get_cached_auth_token()
        if not auth_token:
            xbmcplugin.endOfDirectory(handle=self.__addon_handle)
            return

        log_msg(f"Got auth_token.")

        self.init_spotipy(auth_token)

    def init_spotipy(self, auth_token: str) -> None:
        self.__auth_token = auth_token
        self.__spotipy: spotipy.Spotify = spotify_client.get_spotify(auth_token)
        user = self.__get_current_user()
        self.__userid: str = user["id"]
        self.__username: str = user["email"]
        self.__user_country = user["country"]

    def __get_current_user(self) -> Dict[str, str]:
        for load in (
            lambda: self.__win.getProperty(CURRENT_USER_PROPERTY),
            lambda: open(CURRENT_USER_FILE, encoding="utf-8").read(),
        ):
            try:
                user = json.loads(load() or "{}")
            except (OSError, ValueError):
                continue
            if user.get("id") and user.get("country") and user.get("name"):
                self.__store_current_user(user)
                return user

        me = self.__spotipy.me()
        user = {
            "id": me["id"],
            "email": me.get("email", ""),
            "country": me["country"],
            # shown by the TV interface
            "name": me.get("display_name") or me["id"],
        }
        self.__store_current_user(user)
        return user

    def __store_current_user(self, user: Dict[str, str]) -> None:
        self.__win.setProperty(CURRENT_USER_PROPERTY, json.dumps(user))
        if os.path.exists(CURRENT_USER_FILE):
            return
        try:
            os.makedirs(os.path.dirname(CURRENT_USER_FILE), exist_ok=True)
            with open(CURRENT_USER_FILE, "w", encoding="utf-8") as user_file:
                json.dump(user, user_file)
        except OSError as exc:
            log_exception(exc, "Could not save the current user")

    def __forget_current_user(self) -> None:
        """After signing in, possibly as another user"""
        self.__win.clearProperty(CURRENT_USER_PROPERTY)
        try:
            os.remove(CURRENT_USER_FILE)
        except OSError:
            pass

    def __get_library_total(self, name: str, get_total) -> int:
        try:
            cached = json.loads(self.__win.getProperty(LIBRARY_TOTALS_PROPERTY) or "{}")
        except ValueError:
            cached = {}
        old_total = None
        if cached.get("user") == self.__userid:
            old_total = cached.get("totals", {}).get(name)
        if (
            cached.get("user") != self.__userid
            or time.time() - cached.get("time", 0) > LIBRARY_TOTALS_MAX_AGE_SECS
        ):
            cached = {"user": self.__userid, "time": time.time(), "totals": {}}
        totals = cached["totals"]
        if name not in totals:
            # an expired total is still good enough while requests are throttled
            if old_total is not None and self.__is_rate_limited():
                return old_total
            try:
                with self.__impatient_spotipy(old_total is not None):
                    totals[name] = get_total()
            except SpotifyException as exc:
                if exc.http_status != 429 or old_total is None:
                    raise
                self.__set_rate_limited(f"the total of '{name}'", exc)
                return old_total
            self.__win.setProperty(LIBRARY_TOTALS_PROPERTY, json.dumps(cached))
        return totals[name]

    def __get_library_list_total(self, name: str, get_total, cache_str: str):
        """
        (total, None), or (None, older copy of the list) while Spotify throttles
        requests. Asking for the total must not wait either, when the list was
        cached before.
        """
        stale = self.cache.get(cache_str)
        if stale is not None and self.__is_rate_limited():
            log_msg(f"Requests are throttled, showing an older copy of '{cache_str}'.")
            return None, stale
        try:
            with self.__impatient_spotipy(stale is not None):
                return self.__get_library_total(name, get_total), None
        except SpotifyException as exc:
            if exc.http_status != 429 or stale is None:
                raise
            self.__set_rate_limited(f"the total of '{name}'", exc)
            return None, stale

    def __is_rate_limited(self) -> bool:
        until = self.__win.getProperty(RATE_LIMITED_PROPERTY)
        try:
            return float(until) > time.time()
        except ValueError:
            return False

    def __set_rate_limited(self, what: str, exc: SpotifyException) -> float:
        """Remembers for as long as Spotify asks to wait, returns the seconds"""
        try:
            seconds = float((exc.headers or {}).get("Retry-After"))
        except (TypeError, ValueError):
            seconds = RATE_LIMIT_PAUSE_SECS
        seconds = min(max(seconds, 1), RATE_LIMIT_MAX_PAUSE_SECS)
        log_msg(
            f"Spotify's rate limit is reached for {what}, showing older copies"
            f" for {seconds:.0f}s instead of waiting.",
            xbmc.LOGINFO,
        )
        self.__win.setProperty(RATE_LIMITED_PROPERTY, str(time.time() + seconds))
        return seconds

    @contextlib.contextmanager
    def __impatient_spotipy(self, impatient: bool = True):
        """
        Within it, requests do not wait when Spotify's rate limit is reached, but
        raise a SpotifyException with http_status 429 at once.
        """
        if not impatient:
            yield
            return
        patient_spotipy = self.__spotipy
        self.__spotipy = spotify_client.get_spotify(self.__auth_token, patient=False)
        try:
            yield
        finally:
            self.__spotipy = patient_spotipy

    def __get_fresh_or_stale(
        self,
        cache_str: str,
        checksum: Any,
        fetch: Callable[[], Any],
        expiration: datetime.timedelta = datetime.timedelta(days=30),
        keep_stale_copy: bool = False,
    ) -> Any:
        """
        The result of fetch(), which is cached. But when Spotify's rate limit is
        reached and there is an older copy, the older copy is returned at once
        instead of waiting. The older copy is the cached entry with any checksum,
        or, for entries which expire soon (keep_stale_copy), an extra copy.
        """
        stale_str = f"{cache_str}.stale" if keep_stale_copy else cache_str
        stale = self.cache.get(stale_str)
        if stale is not None and self.__is_rate_limited():
            log_msg(f"Requests are throttled, showing an older copy of '{cache_str}'.")
            return stale
        try:
            with self.__impatient_spotipy(stale is not None):
                data = fetch()
        except SpotifyException as exc:
            if exc.http_status != 429 or stale is None:
                raise
            self.__set_rate_limited(f"'{cache_str}'", exc)
            return stale
        self.cache.set(cache_str, data, checksum=checksum, expiration=expiration)
        if keep_stale_copy:
            self.cache.set(stale_str, data, expiration=STALE_COPY_EXPIRATION)
        return data

    def __clear_library_totals(self) -> None:
        self.__win.clearProperty(LIBRARY_TOTALS_PROPERTY)

    def authenticate_plugin_after_login_failure(self) -> None:
        self.authenticate_plugin(
            self.__addon.getLocalizedString(AUTHENTICATE_INSTRUCTIONS_AFTER_LOGIN_FAIL_STR_ID)
        )

    def authenticate_plugin_request(self) -> None:
        self.authenticate_plugin(self.__addon.getLocalizedString(AUTHENTICATE_INSTRUCTIONS_STR_ID))

    def authenticate_plugin(self, instructions: str) -> None:
        dialog = xbmcgui.Dialog()
        dialog_title = self.__addon.getAddonInfo("name")

        spotty_auth = SpottyAuth(self.__spotty)

        zeroconf_auth = spotty_auth.start_zeroconf_authenticate()
        if zeroconf_auth is None:
            dialog.ok(dialog_title, self.get_zeroconf_program_failed_msg(spotty_auth))
            main_service.abort_main_service = True
            utils.kill_this_plugin()
            return

        dialog.ok(dialog_title, instructions)

        zeroconf_auth.terminate()

        if not spotty_auth.zeroconf_authenticated_ok():
            dialog.ok(dialog_title, self.get_zeroconf_authentication_failed_msg(spotty_auth))
            main_service.abort_main_service = True
            utils.kill_this_plugin()
            return

        spotty_auth.renew_token()
        self.__forget_current_user()
        self.refresh_spotipy()

        dialog.ok(dialog_title, self.get_authenticated_success_msg())

    def get_authenticated_success_msg(self) -> str:
        msg = self.__addon.getLocalizedString(AUTHENTICATE_SUCCESS_STR_ID)

        max_str_len = len(max(msg.split("\n"), key=len))
        blanks = " " * (int(max_str_len / 2) - 1)
        msg += f"\n\n{blanks}'{self.__username}'."

        return msg

    def get_zeroconf_program_failed_msg(self, spotty_auth: SpottyAuth) -> str:
        return (
            f"{spotty_auth.get_zeroconf_program_failed_msg()}\n\n"
            f"{self.__addon.getLocalizedString(TERMINATING_SPOTIFY_PLUGIN_STR_ID)}"
        )

    def get_zeroconf_authentication_failed_msg(self, spotty_auth: SpottyAuth) -> str:
        return (
            f"{spotty_auth.get_zeroconf_authentication_failed_msg()}\n\n"
            f"{self.__addon.getLocalizedString(TERMINATING_SPOTIFY_PLUGIN_STR_ID)}"
        )

    def parse_params(self):
        """parse parameters from the plugin entry path"""
        log_msg(f"sys.argv = {str(sys.argv)}")
        self.__params: Dict[str, Any] = urllib.parse.parse_qs(sys.argv[2][1:])

        action = self.__params.get("action", None)
        if action:
            self.__action = action[0].lower()
            log_msg(f"Set action to '{self.__action}'.")

        playlist_id = self.__params.get("playlistid", None)
        if playlist_id:
            self.__playlist_id = playlist_id[0]
        owner_id = self.__params.get("ownerid", None)
        if owner_id:
            self.__owner_id = owner_id[0]
        track_id = self.__params.get("trackid", None)
        if track_id:
            self.__track_id = track_id[0]
        album_id = self.__params.get("albumid", None)
        if album_id:
            self.__album_id = album_id[0]
        artist_id = self.__params.get("artistid", None)
        if artist_id:
            self.__artist_id = artist_id[0]
        artist_name = self.__params.get("artistname", None)
        if artist_name:
            self.__artist_name = artist_name[0]
        offset = self.__params.get("offset", None)
        if offset:
            self.__offset = int(offset[0])
        filt = self.__params.get("applyfilter", None)
        if filt:
            self.__filter = filt[0]
        snapshot = self.__params.get("snapshot", None)
        if snapshot:
            self.__snapshot = snapshot[0]

    def __cache_checksum(self, opt_value: Any = None) -> str:
        """
        Checksum for cached Spotify data. It does not depend on the user's library
        (saved tracks, albums, followed artists), because the context menus, which
        show whether an item is saved, are built when a list is shown, not cached.
        So a like does not make all cached data invalid.
        """
        result = f"data-{self.__addon.getSetting('cache_checksum')}"
        if opt_value:
            result += f"-{opt_value}"
        return result

    def __library_checksum(self, opt_value: Any = None) -> str:
        """Checksum for the user's library lists, changed by likes etc. in Kodi."""
        if self.__library_version is None:
            self.__library_version = self.cache.get(LIBRARY_VERSION_KEY) or ""
        result = f"library-{self.__addon.getSetting('cache_checksum')}-{self.__library_version}"
        if opt_value is not None:
            result += f"-{opt_value}"
        return result

    def __library_changed(self) -> None:
        """
        After a like, save or follow in Kodi only the library lists are loaded
        again, not all the cached data like refresh_listing does.
        """
        self.__library_version = str(time.time())
        self.cache.set(
            LIBRARY_VERSION_KEY, self.__library_version, expiration=LIBRARY_VERSION_EXPIRATION
        )
        self.__clear_library_totals()
        xbmc.executebuiltin("Container.Refresh")

    def __build_url(self, query: Dict[str, str]) -> str:
        query_encoded = {}
        for key, value in list(query.items()):
            if isinstance(key, str):
                key = key.encode("utf-8")
            if isinstance(value, str):
                value = value.encode("utf-8")
            query_encoded[key] = value

        return self.__base_url + "?" + urllib.parse.urlencode(query_encoded)

    def delete_cache_db(self) -> None:
        log_msg("Deleting plugin cache...")
        simple_db_cache_addon = xbmcaddon.Addon(ADDON_ID)
        db_path = simple_db_cache_addon.getAddonInfo("profile")
        db_file = xbmcvfs.translatePath(f"{db_path}/simplecache.db")
        os.remove(db_file)
        log_msg(f"Deleted simplecache database file {db_file}.")
        self.__clear_library_totals()

        dialog = xbmcgui.Dialog()
        header = self.__addon.getAddonInfo("name")
        msg = self.__addon.getLocalizedString(CACHED_CLEARED_STR_ID)
        dialog.ok(header, msg)

    def refresh_listing(self) -> None:
        self.__clear_library_totals()
        self.__addon.setSetting("cache_checksum", time.strftime("%Y%m%d%H%M%S", time.gmtime()))
        log_msg(f"New cache_checksum = '{self.__addon.getSetting('cache_checksum')}'")
        xbmc.executebuiltin("Container.Refresh")

    def __add_track_listitems(
        self, tracks, append_artist_to_label: bool = False, playlist: Playlist = None
    ) -> None:
        list_items = self.__get_track_list(tracks, append_artist_to_label, playlist)
        xbmcplugin.addDirectoryItems(self.__addon_handle, list_items, totalItems=len(list_items))

    @staticmethod
    def __get_track_name(track, append_artist_to_label: bool) -> str:
        if not append_artist_to_label:
            return track["name"]
        return f"{track['artist']} - {track['name']}"

    @staticmethod
    def __get_track_rating(popularity: int) -> int:
        if not popularity:
            return 0

        return int(math.ceil(popularity * 6 / 100.0)) - 1

    def __get_track_list(
        self, tracks, append_artist_to_label: bool = False, playlist: Playlist = None
    ) -> List[Tuple[str, xbmcgui.ListItem, bool]]:
        # The context menus show whether a track is saved, so they are built here
        # and not cached with the tracks.
        saved_track_ids = set(self.__get_saved_track_ids())
        followed_artist_ids = self.__get_followed_artist_ids()

        list_items = []
        for track in tracks:
            context_items = self.__get_playlist_track_context_menu_items(
                track, saved_track_ids, playlist, followed_artist_ids
            )
            list_items.append(
                self.__get_track_item(track, append_artist_to_label, context_items) + (False,)
            )

        return list_items

    def __get_track_item(
        self,
        track: Dict[str, Any],
        append_artist_to_label: bool = False,
        context_items: List[Tuple[str, str]] = None,
    ) -> Tuple[str, xbmcgui.ListItem]:
        duration = track["duration_ms"] / 1000
        label = self.__get_track_name(track, append_artist_to_label)
        title = label if self.append_artist_to_title else track["name"]

        # Local playback by using proxy on this machine.
        url = f"http://localhost:{PROXY_PORT}/track/{track['id']}/{duration}"

        li = xbmcgui.ListItem(label, offscreen=True)
        li.setProperty("isPlayable", "true")
        li.setInfo(
            "music",
            {
                "title": title,
                "genre": track["genre"],
                "year": track["year"],
                "tracknumber": track["track_number"],
                "album": track["album"]["name"],
                "artist": track["artist"],
                "rating": track["rating"],
                "duration": duration,
            },
        )
        li.setArt({"thumb": track["thumb"]})
        li.setProperty("spotifytrackid", track["id"])
        li.setContentLookup(False)
        if context_items:
            li.addContextMenuItems(context_items, True)
        li.setProperty("do_not_analyze", "true")
        li.setMimeType("audio/wave")

        return url, li

    def __browse_main(self) -> None:
        # Main listing.
        xbmcplugin.setContent(self.__addon_handle, "files")

        items = []
        if self.__addon.getSetting("home_window_show_in_menu") != "false":
            items.append(
                (
                    self.__addon.getLocalizedString(HOME_WINDOW_STR_ID),
                    f"plugin://{ADDON_ID}/?action={self.open_home_window.__name__}",
                    MUSIC_EXPLORE_ICON,
                    False,
                )
            )
        items += [
            (
                self.__addon.getLocalizedString(MY_MUSIC_FOLDER_STR_ID),
                f"plugin://{ADDON_ID}/?action={self.browse_main_library.__name__}",
                MUSIC_LIBRARY_ICON,
                True,
            ),
            (
                self.__addon.getLocalizedString(EXPLORE_STR_ID),
                f"plugin://{ADDON_ID}/?action={self.browse_main_explore.__name__}",
                MUSIC_EXPLORE_ICON,
                True,
            ),
            (
                xbmc.getLocalizedString(KODI_SEARCH_STR_ID),
                f"plugin://{ADDON_ID}/?action={self.search.__name__}",
                MUSIC_SEARCH_ICON,
                True,
            ),
            (
                self.__addon.getLocalizedString(AUTHENTICATE_PLUGIN_STR_ID),
                f"plugin://{ADDON_ID}/?action={self.authenticate_plugin_request.__name__}",
                CLEAR_CACHE_ICON,
                False,
            ),
            (
                self.__addon.getLocalizedString(CLEAR_CACHE_STR_ID),
                f"plugin://{ADDON_ID}/?action={self.delete_cache_db.__name__}",
                CLEAR_CACHE_ICON,
                False,
            ),
        ]

        for item in items:
            li = xbmcgui.ListItem(item[0], path=item[1])
            li.setProperty("IsPlayable", "false")
            li.setArt({"icon": os.path.join(self.__addon_icon_path, item[2])})
            li.addContextMenuItems([], True)
            xbmcplugin.addDirectoryItem(
                handle=self.__addon_handle, url=item[1], listitem=li, isFolder=item[3]
            )

        xbmcplugin.addSortMethod(self.__addon_handle, xbmcplugin.SORT_METHOD_UNSORTED)
        xbmcplugin.endOfDirectory(handle=self.__addon_handle)

        log_msg("Finished setting up main menu.")

    def browse_main_library(self) -> None:
        # Library nodes.
        xbmcplugin.setContent(self.__addon_handle, "files")
        xbmcplugin.setProperty(
            self.__addon_handle,
            "FolderName",
            self.__addon.getLocalizedString(MY_MUSIC_FOLDER_STR_ID),
        )

        items = [
            (
                xbmc.getLocalizedString(KODI_PLAYLISTS_STR_ID),
                f"plugin://{ADDON_ID}/"
                f"?action={self.browse_playlists.__name__}&ownerid={self.__userid}",
                MUSIC_PLAYLISTS_ICON,
            ),
            (
                xbmc.getLocalizedString(KODI_ALBUMS_STR_ID),
                f"plugin://{ADDON_ID}/?action={self.browse_saved_albums.__name__}",
                MUSIC_ALBUMS_ICON,
            ),
            (
                self.__addon.getLocalizedString(LIKED_SONGS_STR_ID),
                f"plugin://{ADDON_ID}/?action={self.browse_saved_tracks.__name__}",
                MUSIC_SONGS_ICON,
            ),
            (
                xbmc.getLocalizedString(KODI_ARTISTS_STR_ID),
                f"plugin://{ADDON_ID}/?action={self.browse_saved_artists.__name__}",
                MUSIC_ARTISTS_ICON,
            ),
            (
                self.__addon.getLocalizedString(FOLLOWED_ARTISTS_STR_ID),
                f"plugin://{ADDON_ID}/?action={self.browse_followed_artists.__name__}",
                MUSIC_ARTISTS_ICON,
            ),
            (
                self.__addon.getLocalizedString(MOST_PLAYED_ARTISTS_STR_ID),
                f"plugin://{ADDON_ID}/?action={self.browse_top_artists.__name__}",
                MUSIC_TOP_ARTISTS_ICON,
            ),
            (
                self.__addon.getLocalizedString(MOST_PLAYED_TRACKS_STR_ID),
                f"plugin://{ADDON_ID}/?action={self.browse_top_tracks.__name__}",
                MUSIC_TOP_TRACKS_ICON,
            ),
        ]

        for item in items:
            li = xbmcgui.ListItem(item[0], path=item[1])
            li.setProperty("do_not_analyze", "true")
            li.setProperty("IsPlayable", "false")
            li.setArt({"icon": os.path.join(self.__addon_icon_path, item[2])})
            li.addContextMenuItems([], True)
            xbmcplugin.addDirectoryItem(
                handle=self.__addon_handle, url=item[1], listitem=li, isFolder=True
            )

        xbmcplugin.addSortMethod(self.__addon_handle, xbmcplugin.SORT_METHOD_UNSORTED)
        xbmcplugin.endOfDirectory(handle=self.__addon_handle)

    def browse_top_artists(self) -> None:
        xbmcplugin.setContent(self.__addon_handle, "artists")
        # The top artists, as in the Spotify app. They are not cached, as this
        # is a single request.
        result = self.__spotipy.current_user_top_artists(limit=TOP_ITEMS_LIMIT, offset=0)
        artists = self.__prepare_artist_listitems(result["items"])
        self.__add_artist_listitems(artists)

        xbmcplugin.addSortMethod(self.__addon_handle, xbmcplugin.SORT_METHOD_UNSORTED)
        xbmcplugin.endOfDirectory(handle=self.__addon_handle)
        if self.default_view_artists:
            xbmc.executebuiltin(f"Container.SetViewMode({self.default_view_artists})")

    def browse_top_tracks(self) -> None:
        xbmcplugin.setContent(self.__addon_handle, "songs")
        # The top tracks, as in the Spotify app. Listing all of them took
        # minutes. They are not cached, as this is a single request.
        results = self.__spotipy.current_user_top_tracks(limit=TOP_ITEMS_LIMIT, offset=0)
        tracks = self.__prepare_track_listitems(tracks=results["items"])
        self.__add_track_listitems(tracks, True)

        xbmcplugin.addSortMethod(self.__addon_handle, xbmcplugin.SORT_METHOD_UNSORTED)
        xbmcplugin.endOfDirectory(handle=self.__addon_handle)
        if self.default_view_songs:
            xbmc.executebuiltin(f"Container.SetViewMode({self.default_view_songs})")

    def __get_explore_categories(self) -> List[Tuple[Any, str, Union[str, Any]]]:
        cache_str = f"spotify.categories.{self.__user_country}"
        # never empty, simplecache ignores empty checksums
        checksum = self.__cache_checksum()
        items = self.cache.get(cache_str, checksum=checksum)
        if items:
            return items
        return self.__get_fresh_or_stale(
            cache_str,
            checksum,
            self.__fetch_explore_categories,
            datetime.timedelta(days=1),
            keep_stale_copy=True,
        )

    def __fetch_explore_categories(self) -> List[Tuple[Any, str, Union[str, Any]]]:
        items = []
        categories = self.__spotipy.categories(
            country=self.__user_country, limit=50, locale=self.__user_country
        )
        count = len(categories["categories"]["items"])
        while categories["categories"]["total"] > count:
            categories["categories"]["items"] += self.__spotipy.categories(
                country=self.__user_country, limit=50, offset=count, locale=self.__user_country
            )["categories"]["items"]
            count += 50

        for item in categories["categories"]["items"]:
            thumb = "DefaultMusicGenre.png"
            for icon in item["icons"]:
                thumb = icon["url"]
                break
            items.append(
                (
                    item["name"],
                    f"plugin://{ADDON_ID}/"
                    f"?action={self.browse_category.__name__}&applyfilter={item['id']}",
                    thumb,
                )
            )
        return items

    def browse_main_explore(self) -> None:
        # Explore nodes.
        xbmcplugin.setContent(self.__addon_handle, "files")
        xbmcplugin.setProperty(
            self.__addon_handle, "FolderName", self.__addon.getLocalizedString(EXPLORE_STR_ID)
        )
        items = [
            (
                self.__addon.getLocalizedString(FEATURED_PLAYLISTS_STR_ID),
                f"plugin://{ADDON_ID}/"
                f"?action={self.browse_playlists.__name__}&applyfilter=featured",
                MUSIC_PLAYLISTS_ICON,
            ),
            (
                self.__addon.getLocalizedString(ALL_NEW_RELEASES_STR_ID),
                f"plugin://{ADDON_ID}/?action={self.browse_new_releases.__name__}",
                MUSIC_ALBUMS_ICON,
            ),
        ]

        # Add categories.
        items += self.__get_explore_categories()
        for item in items:
            li = xbmcgui.ListItem(item[0], path=item[1])
            li.setProperty("do_not_analyze", "true")
            li.setProperty("IsPlayable", "false")
            # Categories have image urls or Kodi's default images, the
            # other entries the add-on's icons.
            if "://" in item[2] or item[2].startswith("Default"):
                li.setArt({"icon": item[2], "thumb": item[2]})
            else:
                li.setArt({"icon": os.path.join(self.__addon_icon_path, item[2])})
            li.addContextMenuItems([], True)
            xbmcplugin.addDirectoryItem(
                handle=self.__addon_handle, url=item[1], listitem=li, isFolder=True
            )

        xbmcplugin.addSortMethod(self.__addon_handle, xbmcplugin.SORT_METHOD_UNSORTED)
        xbmcplugin.endOfDirectory(handle=self.__addon_handle)

    def __get_album_tracks(self, album: Dict[str, Any]) -> List[Dict[str, Any]]:
        cache_str = f"spotify.albumtracks{album['id']}"
        checksum = self.__cache_checksum()

        album_tracks = self.cache.get(cache_str, checksum=checksum)
        if album_tracks:
            cache_log(
                f'Retrieved {album["tracks"]["total"]} cached tracks for album "{album["name"]}".'
            )
        else:
            # The album already has the first page of its tracks. Only fetch the rest.
            # These tracks have all that is shown, so they are not fetched again
            # in full (in chunks of 20, with the throttled shared client id), which
            # would only add their popularity.
            tracks = [dict(track) for track in album["tracks"].get("items", []) if track]
            while album["tracks"]["total"] > len(tracks):
                page = self.__spotipy.album_tracks(
                    album["id"], market=self.__user_country, limit=50, offset=len(tracks)
                )["items"]
                if not page:
                    break
                tracks += [dict(track) for track in page if track]
            # without its tracks, every track would contain all the others
            album_details = {key: value for key, value in album.items() if key != "tracks"}
            album_tracks = self.__prepare_track_listitems(
                tracks=tracks, album_details=album_details
            )
            self.cache.set(cache_str, album_tracks, checksum=checksum)
            cache_log(
                f'Retrieved {album["tracks"]["total"]} UNCACHED tracks for album "{album["name"]}".'
            )

        return album_tracks

    def __get_album(self, album_id: str) -> Dict[str, Any]:
        # Albums do not change, so do not ask Spotify again on every visit.
        cache_str = f"spotify.album.{album_id}"
        checksum = self.__addon.getSetting("cache_checksum")
        album = self.cache.get(cache_str, checksum=checksum)
        if album:
            return album
        album = self.__spotipy.album(album_id, market=self.__user_country)
        self.cache.set(cache_str, album, checksum=checksum, expiration=ALBUM_CACHE_EXPIRATION)
        return album

    def browse_album(self) -> None:
        xbmcplugin.setContent(self.__addon_handle, "songs")
        album = self.__get_album(self.__album_id)
        xbmcplugin.setProperty(self.__addon_handle, "FolderName", album["name"])
        tracks = self.__get_album_tracks(album)
        if album.get("album_type") == "compilation":
            self.__add_track_listitems(tracks, True)
        else:
            self.__add_track_listitems(tracks)
        xbmcplugin.addSortMethod(self.__addon_handle, xbmcplugin.SORT_METHOD_UNSORTED)
        xbmcplugin.addSortMethod(self.__addon_handle, xbmcplugin.SORT_METHOD_TRACKNUM)
        xbmcplugin.addSortMethod(self.__addon_handle, xbmcplugin.SORT_METHOD_TITLE)
        xbmcplugin.addSortMethod(self.__addon_handle, xbmcplugin.SORT_METHOD_VIDEO_YEAR)
        xbmcplugin.addSortMethod(self.__addon_handle, xbmcplugin.SORT_METHOD_SONG_RATING)
        xbmcplugin.addSortMethod(self.__addon_handle, xbmcplugin.SORT_METHOD_ARTIST)
        xbmcplugin.endOfDirectory(handle=self.__addon_handle)
        if self.default_view_songs:
            xbmc.executebuiltin(f"Container.SetViewMode({self.default_view_songs})")

    def artist_top_tracks(self) -> None:
        xbmcplugin.setContent(self.__addon_handle, "songs")
        xbmcplugin.setProperty(
            self.__addon_handle,
            "FolderName",
            self.__addon.getLocalizedString(ARTIST_TOP_TRACKS_STR_ID),
        )
        tracks = self.__spotipy.artist_top_tracks(self.__artist_id, country=self.__user_country)
        tracks = self.__prepare_track_listitems(tracks=tracks["tracks"])
        self.__add_track_listitems(tracks)
        xbmcplugin.addSortMethod(self.__addon_handle, xbmcplugin.SORT_METHOD_UNSORTED)
        xbmcplugin.addSortMethod(self.__addon_handle, xbmcplugin.SORT_METHOD_TRACKNUM)
        xbmcplugin.addSortMethod(self.__addon_handle, xbmcplugin.SORT_METHOD_TITLE)
        xbmcplugin.addSortMethod(self.__addon_handle, xbmcplugin.SORT_METHOD_VIDEO_YEAR)
        xbmcplugin.addSortMethod(self.__addon_handle, xbmcplugin.SORT_METHOD_SONG_RATING)
        xbmcplugin.endOfDirectory(handle=self.__addon_handle)
        if self.default_view_songs:
            xbmc.executebuiltin(f"Container.SetViewMode({self.default_view_songs})")

    def related_artists(self) -> None:
        xbmcplugin.setContent(self.__addon_handle, "artists")
        xbmcplugin.setProperty(
            self.__addon_handle,
            "FolderName",
            self.__addon.getLocalizedString(RELATED_ARTISTS_STR_ID),
        )
        cache_str = f"spotify.relatedartists.{self.__artist_id}"
        checksum = self.__cache_checksum()
        artists = self.cache.get(cache_str, checksum=checksum)
        if artists:
            cache_log(f'Retrieved {len(artists)} cached related artists for "{self.__artist_id}".')
        else:
            artists = self.__spotipy.artist_related_artists(self.__artist_id)
            artists = self.__prepare_artist_listitems(artists["artists"])
            self.cache.set(cache_str, artists, checksum=checksum)
            cache_log(
                f'Retrieved {_get_len(artists)} UNCACHED related artists for "{self.__artist_id}".'
            )
        self.__add_artist_listitems(artists)
        xbmcplugin.addSortMethod(self.__addon_handle, xbmcplugin.SORT_METHOD_UNSORTED)
        xbmcplugin.endOfDirectory(handle=self.__addon_handle)
        if self.default_view_artists:
            xbmc.executebuiltin(f"Container.SetViewMode({self.default_view_artists})")

    def __get_playlist_details(self, playlist_id: str, snapshot: str = "") -> Playlist:
        cache_str = f"spotify.playlistdetails.{playlist_id}"
        if snapshot:
            checksum = f"{snapshot}-{self.__addon.getSetting('cache_checksum')}"
            playlist_details = self.cache.get(cache_str, checksum=checksum)
            if playlist_details:
                cache_log(f'Retrieved cached playlist details for "{playlist_id}" by snapshot.')
                return playlist_details

        # A changed playlist was cached before with another checksum. While Spotify
        # throttles requests, that older copy is shown instead of waiting.
        stale = self.cache.get(cache_str)
        if stale and self.__is_rate_limited():
            log_msg(f"Requests are throttled, showing an older copy of playlist '{playlist_id}'.")
            return stale
        try:
            with self.__impatient_spotipy(bool(stale)):
                return self.__fetch_playlist_details(playlist_id, cache_str, snapshot)
        except SpotifyException as exc:
            if exc.http_status != 429 or not stale:
                raise
            self.__set_rate_limited(f"playlist '{playlist_id}'", exc)
            return stale

    def __fetch_playlist_details(self, playlist_id: str, cache_str: str, snapshot: str) -> Playlist:
        playlist = self.__spotipy.playlist(
            playlist_id, fields="tracks(total),name,owner(id),id", market=self.__user_country
        )
        if snapshot:
            checksum = f"{snapshot}-{self.__addon.getSetting('cache_checksum')}"
            playlist_details = None
        else:
            checksum = self.__cache_checksum(playlist["tracks"]["total"])
            playlist_details = self.cache.get(cache_str, checksum=checksum)
        if playlist_details:
            cache_log(
                f'Retrieved {playlist["tracks"]["total"]} cached playlist details'
                f' for "{playlist["name"]}".'
            )
            return playlist_details

        # Get listing from api.
        playlist_details = playlist
        items = []
        while playlist["tracks"]["total"] > len(items):
            page = self.__spotipy.playlist_items(
                playlist["id"],
                market=self.__user_country,
                fields="",
                limit=50,
                offset=len(items),
            )["items"]
            if not page:
                break
            items += page
        playlist_details["tracks"]["items"] = self.__prepare_track_listitems(
            tracks=items, playlist_details=playlist
        )
        self.cache.set(cache_str, playlist_details, checksum=checksum)
        cache_log(
            f'Retrieved {playlist["tracks"]["total"]} UNCACHED playlist details'
            f' for "{playlist["name"]}".'
        )
        return playlist_details

    def browse_playlist(self) -> None:
        xbmcplugin.setContent(self.__addon_handle, "songs")
        self.__count_playlist_usage(self.__playlist_id)
        playlist_details = self.__get_playlist_details(self.__playlist_id, self.__snapshot)
        xbmcplugin.setProperty(self.__addon_handle, "FolderName", playlist_details["name"])
        self.__add_track_listitems(playlist_details["tracks"]["items"], True, playlist_details)
        xbmcplugin.addSortMethod(self.__addon_handle, xbmcplugin.SORT_METHOD_UNSORTED)
        xbmcplugin.endOfDirectory(handle=self.__addon_handle)
        if self.default_view_songs:
            xbmc.executebuiltin(f"Container.SetViewMode({self.default_view_songs})")

    def browse_playlist_tail(self) -> None:
        """
        The last tracks of a playlist. Used for the "recently played" playlist,
        which the service appends every played track to, so it grows long and
        changes all the time.
        """
        xbmcplugin.setContent(self.__addon_handle, "songs")
        # cached by the snapshot id, like playlists, see __get_playlist_details
        cache_str = f"spotify.playlisttail.{self.__playlist_id}"
        checksum = f"{self.__snapshot}-{self.__addon.getSetting('cache_checksum')}"
        tracks = self.cache.get(cache_str, checksum=checksum) if self.__snapshot else None
        if not tracks:
            total = self.__params.get("total", [""])[0]
            if total.isdigit() and self.__owner_id:
                # known from the playlists listing, saves a request
                total = int(total)
                playlist = {
                    "id": self.__playlist_id,
                    "name": self.__addon.getSetting("my_recently_played_playlist_name"),
                    "owner": {"id": self.__owner_id},
                }
            else:
                playlist = self.__spotipy.playlist(
                    self.__playlist_id,
                    fields="tracks(total),name,owner(id),id",
                    market=self.__user_country,
                )
                total = playlist["tracks"]["total"]
            items = []
            for offset in range(max(0, total - PLAYLIST_TAIL_LIMIT), total, 50):
                items += self.__spotipy.playlist_items(
                    playlist["id"], market=self.__user_country, limit=50, offset=offset
                )["items"]
            tracks = self.__prepare_track_listitems(tracks=items, playlist_details=playlist)
            if self.__snapshot:
                self.cache.set(cache_str, tracks, checksum=checksum)
        tail_playlist = {
            "id": self.__playlist_id,
            "name": self.__addon.getSetting("my_recently_played_playlist_name"),
            "owner": {"id": self.__owner_id},
        }
        self.__add_track_listitems(tracks, True, tail_playlist)
        xbmcplugin.addSortMethod(self.__addon_handle, xbmcplugin.SORT_METHOD_UNSORTED)
        xbmcplugin.endOfDirectory(handle=self.__addon_handle)

    def play_playlist(self) -> None:
        """play entire playlist"""
        self.__count_playlist_usage(self.__playlist_id)
        playlist_details = self.__get_playlist_details(self.__playlist_id, self.__snapshot)
        log_msg(f"Start playing playlist '{playlist_details['name']}'.")

        utils.stop_video_playback()
        kodi_playlist = xbmc.PlayList(0)
        kodi_playlist.clear()

        def add_to_playlist(trk) -> None:
            url, li = self.__get_track_item(trk, True)
            kodi_playlist.add(url, li)

        # Add first track and start playing.
        add_to_playlist(playlist_details["tracks"]["items"][0])
        kodi_player = xbmc.Player()
        kodi_player.play(kodi_playlist)

        # Add remaining tracks to the playlist while already playing.
        for track in playlist_details["tracks"]["items"][1:]:
            add_to_playlist(track)

    @staticmethod
    def __load_playlist_usage() -> Dict[str, int]:
        try:
            with open(PLAYLIST_USAGE_FILE, encoding="utf-8") as usage_file:
                usage = json.load(usage_file)
            return usage if isinstance(usage, dict) else {}
        except (OSError, ValueError):
            return {}

    def __count_playlist_usage(self, playlist_id: str) -> None:
        if not playlist_id:
            return
        usage = self.__load_playlist_usage()
        usage[playlist_id] = usage.get(playlist_id, 0) + 1
        try:
            os.makedirs(os.path.dirname(PLAYLIST_USAGE_FILE), exist_ok=True)
            with open(PLAYLIST_USAGE_FILE, "w", encoding="utf-8") as usage_file:
                json.dump(usage, usage_file)
        except OSError as exc:
            log_exception(exc, "Could not save the playlist usage")

    def __is_playlist_cached(self, playlist_id: str, snapshot: str) -> bool:
        checksum = f"{snapshot}-{self.__addon.getSetting('cache_checksum')}"
        return bool(self.cache.get(f"spotify.playlistdetails.{playlist_id}", checksum=checksum))

    def preload_playlists(self) -> None:
        """
        Load the user's playlists into the cache, the most opened first. Runs
        in the background, started by the service.
        """
        monitor = xbmc.Monitor()
        heartbeat = self.__win.getProperty(PRELOAD_PROPERTY)
        if heartbeat and time.time() - float(heartbeat) < PRELOAD_STALE_SECS:
            log_msg("Playlists are already being preloaded.")
            return

        def wait(seconds: float) -> bool:
            """Wait, but also while the user browses. False if Kodi exits."""
            end = time.time() + seconds
            while True:
                self.__win.setProperty(PRELOAD_PROPERTY, str(time.time()))
                last_request = float(self.__win.getProperty(LAST_REQUEST_PROPERTY) or 0)
                remaining = max(end, last_request + PRELOAD_IDLE_SECS) - time.time()
                if remaining <= 0:
                    return True
                if monitor.waitForAbort(min(remaining, 5)):
                    return False

        try:
            if not wait(0):
                return
            usage = self.__load_playlist_usage()
            recently_played = self.__addon.getSetting("my_recently_played_playlist_name")
            playlists = [
                playlist
                for playlist in self.__get_user_playlists(self.__userid)
                # the recently played playlist is long and changes all the time
                if playlist.get("name") != recently_played
            ]
            # most opened first, otherwise in Spotify's order (recent first)
            playlists.sort(key=lambda playlist: -usage.get(playlist["id"], 0))
            pause = (
                PRELOAD_PAUSE_OWN_CLIENT_ID_SECS
                if utils.get_own_auth_token()
                else PRELOAD_PAUSE_SECS
            )

            loaded = 0
            for playlist in playlists:
                snapshot = playlist.get("snapshot_id") or ""
                if not snapshot or self.__is_playlist_cached(playlist["id"], snapshot):
                    continue
                if not wait(pause if loaded else 0):
                    return
                log_msg(f"Preloading playlist '{playlist.get('name')}'.")
                while True:
                    # no waiting for Spotify's rate limit, but a pause, so that
                    # the user's own clicks get the requests first
                    try:
                        with self.__impatient_spotipy():
                            self.__fetch_playlist_details(
                                playlist["id"], f"spotify.playlistdetails.{playlist['id']}", snapshot
                            )
                        break
                    except SpotifyException as exc:
                        if exc.http_status != 429:
                            raise
                        seconds = self.__set_rate_limited("preloading the playlists", exc)
                        # the user's own clicks get the requests first
                        if not wait(max(seconds, pause)):
                            return
                loaded += 1
            log_msg(f"Preloaded {loaded} of {len(playlists)} playlists.")
        finally:
            self.__win.clearProperty(PRELOAD_PROPERTY)

    def __get_category(self, categoryid: str) -> Playlist:
        cache_str = f"spotify.category.{categoryid}.{self.__user_country}"
        checksum = self.__cache_checksum()
        playlists = self.cache.get(cache_str, checksum=checksum)
        if playlists:
            return playlists

        def fetch() -> Playlist:
            category = self.__spotipy.category(
                categoryid, country=self.__user_country, locale=self.__user_country
            )
            result = self.__spotipy.category_playlists(
                categoryid, country=self.__user_country, limit=50, offset=0
            )
            result["category"] = category["name"]
            count = len(result["playlists"]["items"])
            while result["playlists"]["total"] > count:
                result["playlists"]["items"] += self.__spotipy.category_playlists(
                    categoryid, country=self.__user_country, limit=50, offset=count
                )["playlists"]["items"]
                count += 50
            result["playlists"]["items"] = self.__prepare_playlist_listitems(
                result["playlists"]["items"]
            )
            return result

        return self.__get_fresh_or_stale(
            cache_str, checksum, fetch, BROWSE_CACHE_EXPIRATION, keep_stale_copy=True
        )

    def browse_category(self) -> None:
        xbmcplugin.setContent(self.__addon_handle, "files")
        playlists = self.__get_category(self.__filter)
        self.__add_playlist_listitems(playlists["playlists"]["items"])
        xbmcplugin.setProperty(self.__addon_handle, "FolderName", playlists["category"])
        xbmcplugin.addSortMethod(self.__addon_handle, xbmcplugin.SORT_METHOD_UNSORTED)
        xbmcplugin.endOfDirectory(handle=self.__addon_handle)
        if self.default_view_category:
            xbmc.executebuiltin(f"Container.SetViewMode({self.default_view_category})")

    def follow_playlist(self) -> None:
        self.__spotipy.current_user_follow_playlist(self.__playlist_id)
        xbmcplugin.endOfDirectory(handle=self.__addon_handle)
        self.__library_changed()

    def add_track_to_playlist(self) -> None:
        xbmc.executebuiltin("ActivateWindow(busydialog)")

        if not self.__track_id and xbmc.getInfoLabel("MusicPlayer.(1).Property(spotifytrackid)"):
            self.__track_id = xbmc.getInfoLabel("MusicPlayer.(1).Property(spotifytrackid)")

        own_playlists, own_playlist_names = utils.get_user_playlists(self.__spotipy, 50)
        own_playlist_names.append(xbmc.getLocalizedString(KODI_NEW_PLAYLIST_STR_ID))

        xbmc.executebuiltin("Dialog.Close(busydialog)")
        select = xbmcgui.Dialog().select(
            xbmc.getLocalizedString(KODI_SELECT_PLAYLIST_STR_ID), own_playlist_names
        )
        if select != -1 and own_playlist_names[select] == xbmc.getLocalizedString(
            KODI_NEW_PLAYLIST_STR_ID
        ):
            # create new playlist...
            kb = xbmc.Keyboard("", xbmc.getLocalizedString(KODI_ENTER_NEW_PLAYLIST_STR_ID))
            kb.setHiddenInput(False)
            kb.doModal()
            if kb.isConfirmed():
                name = kb.getText()
                playlist = self.__spotipy.user_playlist_create(self.__userid, name, False)
                self.__spotipy.playlist_add_items(playlist["id"], [self.__track_id])
        elif select != -1:
            playlist = own_playlists[select]
            self.__spotipy.playlist_add_items(playlist["id"], [self.__track_id])
        if select != -1:
            # the playlist has a new snapshot id
            self.__library_changed()

    def remove_track_from_playlist(self) -> None:
        self.__spotipy.playlist_remove_all_occurrences_of_items(
            self.__playlist_id, [self.__track_id]
        )
        self.__library_changed()

    def unfollow_playlist(self) -> None:
        self.__spotipy.current_user_unfollow_playlist(self.__playlist_id)
        xbmcplugin.endOfDirectory(handle=self.__addon_handle)
        self.__library_changed()

    def follow_artist(self) -> None:
        self.__spotipy.user_follow_artists([self.__artist_id])
        xbmcplugin.endOfDirectory(handle=self.__addon_handle)
        self.__library_changed()

    def unfollow_artist(self) -> None:
        self.__spotipy.user_unfollow_artists([self.__artist_id])
        xbmcplugin.endOfDirectory(handle=self.__addon_handle)
        self.__library_changed()

    def save_album(self) -> None:
        self.__spotipy.current_user_saved_albums_add([self.__album_id])
        xbmcplugin.endOfDirectory(handle=self.__addon_handle)
        self.__library_changed()

    def remove_album(self) -> None:
        self.__spotipy.current_user_saved_albums_delete([self.__album_id])
        xbmcplugin.endOfDirectory(handle=self.__addon_handle)
        self.__library_changed()

    def save_track(self) -> None:
        self.__spotipy.current_user_saved_tracks_add([self.__track_id])
        xbmcplugin.endOfDirectory(handle=self.__addon_handle)
        self.__library_changed()

    def remove_track(self) -> None:
        self.__spotipy.current_user_saved_tracks_delete([self.__track_id])
        xbmcplugin.endOfDirectory(handle=self.__addon_handle)
        self.__library_changed()

    def __get_featured_playlists(self) -> Playlist:
        cache_str = f"spotify.featuredplaylists.{self.__user_country}"
        checksum = self.__cache_checksum()
        playlists = self.cache.get(cache_str, checksum=checksum)
        if playlists:
            return playlists

        def fetch() -> Playlist:
            result = self.__spotipy.featured_playlists(
                country=self.__user_country, limit=50, offset=0
            )
            count = len(result["playlists"]["items"])
            while result["playlists"]["total"] > count:
                result["playlists"]["items"] += self.__spotipy.featured_playlists(
                    country=self.__user_country, limit=50, offset=count
                )["playlists"]["items"]
                count += 50
            result["playlists"]["items"] = self.__prepare_playlist_listitems(
                result["playlists"]["items"]
            )
            return result

        return self.__get_fresh_or_stale(
            cache_str, checksum, fetch, BROWSE_CACHE_EXPIRATION, keep_stale_copy=True
        )

    def __get_user_playlists(self, userid):
        cache_str = f"spotify.userplaylists.{userid}"
        # never empty, simplecache ignores empty checksums
        checksum = self.__library_checksum("snapshots")
        # The last complete listing is only a fallback while requests are throttled,
        # so it is kept across likes and follows.
        fallback_checksum = f"snapshots-{self.__addon.getSetting('cache_checksum')}"

        cached_playlists = self.cache.get(cache_str, checksum=checksum)
        if cached_playlists:
            playlists = cached_playlists
            cache_log(f'Retrieved {len(playlists)} cached playlists for user "{self.__userid}".')
        else:
            def get_page(offset):
                if userid == self.__userid:
                    # the same, but also available for apps in development mode
                    return self.__spotipy.current_user_playlists(limit=50, offset=offset)
                return self.__spotipy.user_playlists(userid, limit=50, offset=offset)

            fallback_str = f"spotify.userplaylists.complete.{userid}"
            fallback = self.cache.get(fallback_str)
            if fallback and self.__is_rate_limited():
                log_msg(f"Requests are throttled, showing the last listing of '{userid}'.")
                return fallback
            try:
                with self.__impatient_spotipy(bool(fallback)):
                    page = get_page(0)
                    items = page["items"]
                    for offset in range(50, page["total"], 50):
                        items += get_page(offset)["items"]
            except spotipy.SpotifyException as exc:
                if not fallback:
                    raise
                if exc.http_status == 429:
                    self.__set_rate_limited(f"the playlists of '{userid}'", exc)
                log_msg(
                    f"Listing the playlists of user '{userid}' failed ({exc.http_status}),"
                    f" using the last complete listing of {len(fallback)} playlists."
                )
                return fallback
            # An incomplete listing must not be cached, it would be shown until
            # the cache expires.
            if len(items) >= page["total"]:
                playlists = self.__prepare_playlist_listitems(items)
                self.cache.set(
                    cache_str, playlists, checksum=checksum, expiration=USER_PLAYLISTS_EXPIRATION
                )
                self.cache.set(
                    fallback_str,
                    playlists,
                    checksum=fallback_checksum,
                    expiration=USER_PLAYLISTS_FALLBACK_EXPIRATION,
                )
            else:
                fallback = self.cache.get(fallback_str)
                if fallback:
                    log_msg(
                        f"Got only {len(items)} of {page['total']} playlists for user"
                        f" '{userid}', using the last complete listing of {len(fallback)}."
                    )
                    return fallback
                log_msg(
                    f"Got only {len(items)} of {page['total']} playlists for user '{userid}',"
                    f" not caching them."
                )
                playlists = self.__prepare_playlist_listitems(items)
            cache_log(
                f'Retrieved {_get_len(playlists)} UNCACHED playlists for user "{self.__userid}".'
            )

        return playlists

    def __get_curuser_playlistids(self) -> List[str]:
        # Needed for the context menus of every playlist listing, so the total is
        # kept for a while like the other library totals.
        cache_str = f"spotify.userplaylistids.{self.__userid}"
        total, stale = self.__get_library_list_total(
            "playlists",
            lambda: self.__spotipy.current_user_playlists(limit=1, offset=0)["total"],
            cache_str,
        )
        if total is None:
            return stale
        checksum = self.__library_checksum(total)
        playlist_ids = self.cache.get(cache_str, checksum=checksum)
        # an incomplete list may have been cached by earlier versions
        if playlist_ids and len(playlist_ids) >= total:
            log_msg(
                f'Retrieved {len(playlist_ids)} cached playlist ids for user "{self.__userid}".'
            )
        else:
            stale = self.cache.get(cache_str)
            if stale and self.__is_rate_limited():
                return stale
            playlist_ids = []
            try:
                with self.__impatient_spotipy(bool(stale)):
                    for offset in range(0, total, 50):
                        page = self.__spotipy.current_user_playlists(limit=50, offset=offset)
                        if not page["items"]:
                            break
                        playlist_ids += [playlist["id"] for playlist in page["items"] if playlist]
            except SpotifyException as exc:
                if exc.http_status != 429 or not stale:
                    raise
                self.__set_rate_limited("the own playlist ids", exc)
                return stale
            # Spotify may return only part of the playlists while requests are
            # throttled, see USER_PLAYLISTS_FALLBACK_EXPIRATION
            if len(playlist_ids) >= total:
                self.cache.set(cache_str, playlist_ids, checksum=checksum)
            else:
                log_msg(f"Got only {len(playlist_ids)} of {total} playlist ids, not caching them.")
            cache_log(
                f'Retrieved {_get_len(playlist_ids)} UNCACHED playlist ids for user "{self.__userid}".'
            )
        return playlist_ids

    def browse_playlists(self) -> None:
        xbmcplugin.setContent(self.__addon_handle, "files")
        if self.__filter == "featured":
            playlists = self.__get_featured_playlists()
            xbmcplugin.setProperty(self.__addon_handle, "FolderName", playlists["message"])
            playlists = playlists["playlists"]["items"]
        else:
            xbmcplugin.setProperty(
                self.__addon_handle, "FolderName", xbmc.getLocalizedString(KODI_PLAYLISTS_STR_ID)
            )
            playlists = self.__get_user_playlists(self.__owner_id)
            if self.__owner_id == self.__userid:
                # first, as in the Spotify apps
                self.__add_liked_songs_listitem()

        self.__add_playlist_listitems(playlists)
        xbmcplugin.addSortMethod(self.__addon_handle, xbmcplugin.SORT_METHOD_UNSORTED)
        xbmcplugin.endOfDirectory(handle=self.__addon_handle)
        if self.default_view_playlists:
            xbmc.executebuiltin(f"Container.SetViewMode({self.default_view_playlists})")

    def __get_new_releases(self):
        cache_str = f"spotify.newreleases.{self.__user_country}"
        checksum = self.__cache_checksum()
        albums = self.cache.get(cache_str, checksum=checksum)
        if albums:
            return albums

        def fetch() -> List[Dict[str, Any]]:
            result = self.__spotipy.new_releases(country=self.__user_country, limit=50, offset=0)
            count = len(result["albums"]["items"])
            while result["albums"]["total"] > count:
                result["albums"]["items"] += self.__spotipy.new_releases(
                    country=self.__user_country, limit=50, offset=count
                )["albums"]["items"]
                count += 50
            # as listed, see __get_artist_albums
            return self.__prepare_album_listitems(
                albums=[album for album in result["albums"]["items"] if album]
            )

        return self.__get_fresh_or_stale(
            cache_str, checksum, fetch, BROWSE_CACHE_EXPIRATION, keep_stale_copy=True
        )

    def browse_new_releases(self) -> None:
        xbmcplugin.setContent(self.__addon_handle, "albums")
        xbmcplugin.setProperty(
            self.__addon_handle,
            "FolderName",
            self.__addon.getLocalizedString(ALL_NEW_RELEASES_STR_ID),
        )
        albums = self.__get_new_releases()
        self.__add_album_listitems(albums)
        xbmcplugin.addSortMethod(self.__addon_handle, xbmcplugin.SORT_METHOD_UNSORTED)
        xbmcplugin.endOfDirectory(handle=self.__addon_handle)
        if self.default_view_albums:
            xbmc.executebuiltin(f"Container.SetViewMode({self.default_view_albums})")

    def __prepare_track_listitems(
        self, track_ids=None, tracks=None, playlist_details=None, album_details=None
    ) -> List[Dict[str, Any]]:
        if tracks is None:
            tracks = []
        if track_ids is None:
            track_ids = []

        new_tracks: List[Dict[str, Any]] = []

        # For tracks, we always get the full details unless full tracks already supplied.
        if track_ids and not tracks:
            for chunk in get_chunks(track_ids, 20):
                tracks += self.__spotipy.tracks(chunk, market=self.__user_country)["tracks"]

        for track in tracks:
            if track.get("track"):
                track = track["track"]
            if album_details:
                track["album"] = album_details
            if track.get("images"):
                thumb = track["images"][0]["url"]
            elif track.get("album", {}).get("images"):
                thumb = track["album"]["images"][0]["url"]
            else:
                thumb = "DefaultMusicSongs.png"
            track["thumb"] = thumb

            # Skip local tracks in playlists.
            if not track.get("id"):
                continue

            if "artists" in track:
                artists = []
                for artist in track["artists"]:
                    if artist["name"]:
                        artists.append(artist["name"])
                if artists:
                    track["artist"] = " / ".join(artists)
                    track["artistid"] = track["artists"][0]["id"]

            if "album" not in track:
                track["genre"] = []
                track["year"] = 1900
            else:
                track["genre"] = " / ".join(track["album"].get("genres", []))

                # Allow for 'release_date' being empty.
                release_date = (
                    "0" if "album" not in track else track["album"].get("release_date", "0")
                )
                track["year"] = (
                    1900
                    if not release_date
                    else int(track["album"].get("release_date", "0").split("-")[0])
                )

            track["rating"] = int(self.__get_track_rating(int(track.get("popularity", "0"))))

            if playlist_details:
                track["playlistid"] = playlist_details["id"]

            new_tracks.append(track)

        return new_tracks

    def __get_playlist_track_context_menu_items(
        self, track, saved_track_ids: Set[str], playlist_details, followed_artists: Set[str]
    ) -> List[Tuple[str, str]]:
        # Use original track id for actions when the track was relinked.
        if track.get("linked_from"):
            real_track_id = track["linked_from"]["id"]
            real_track_uri = track["linked_from"]["uri"]
        else:
            real_track_id = track["id"]
            real_track_uri = track["uri"]

        context_items = [
            (
                self.__addon.getLocalizedString(REFRESH_LISTING_STR_ID),
                f"RunPlugin(plugin://{ADDON_ID}/" f"?action={self.refresh_listing.__name__})",
            )
        ]

        if track["id"] in saved_track_ids:
            context_items.append(
                (
                    self.__addon.getLocalizedString(REMOVE_TRACKS_FROM_MY_MUSIC_STR_ID),
                    f"RunPlugin(plugin://{ADDON_ID}/"
                    f"?action={self.remove_track.__name__}&trackid={real_track_id})",
                )
            )
        else:
            context_items.append(
                (
                    self.__addon.getLocalizedString(SAVE_TRACKS_TO_MY_MUSIC_STR_ID),
                    f"RunPlugin(plugin://{ADDON_ID}/"
                    f"?action={self.save_track.__name__}&trackid={real_track_id})",
                )
            )

        if playlist_details and (playlist_details.get("owner") or {}).get("id") == self.__userid:
            context_items.append(
                (
                    f"{self.__addon.getLocalizedString(REMOVE_FROM_PLAYLIST_STR_ID)}"
                    f" {playlist_details['name']}",
                    f"RunPlugin(plugin://{ADDON_ID}/"
                    f"?action={self.remove_track_from_playlist.__name__}&trackid="
                    f"{real_track_uri}&playlistid={playlist_details['id']})",
                )
            )

        context_items.append(
            (
                xbmc.getLocalizedString(KODI_ADD_TO_PLAYLIST_STR_ID),
                f"RunPlugin(plugin://{ADDON_ID}/"
                f"?action={self.add_track_to_playlist.__name__}&trackid={real_track_uri})",
            )
        )

        if "artistid" in track:
            context_items.append(
                (
                    self.__addon.getLocalizedString(ARTIST_TOP_TRACKS_STR_ID),
                    f"Container.Update(plugin://{ADDON_ID}/"
                    f"?action={self.artist_top_tracks.__name__}&artistid={track['artistid']})",
                )
            )
            context_items.append(
                (
                    self.__addon.getLocalizedString(ALL_ALBUMS_FOR_ARTIST_STR_ID),
                    f"Container.Update(plugin://{ADDON_ID}/"
                    f"?action={self.browse_artist_just_albums.__name__}"
                    f"&artistid={track['artistid']})",
                )
            )
            context_items.append(
                (
                    self.__addon.getLocalizedString(ALL_SINGLES_FOR_ARTIST_STR_ID),
                    f"Container.Update(plugin://{ADDON_ID}/"
                    f"?action={self.browse_artist_just_singles.__name__}"
                    f"&artistid={track['artistid']})",
                )
            )
            context_items.append(
                (
                    self.__addon.getLocalizedString(ALL_APPEARS_ON_FOR_ARTIST_STR_ID),
                    f"Container.Update(plugin://{ADDON_ID}/"
                    f"?action={self.browse_artist_just_appears_on.__name__}"
                    f"&artistid={track['artistid']})",
                )
            )
            context_items.append(
                (
                    self.__addon.getLocalizedString(EVERYTHING_FOR_ARTIST_STR_ID),
                    f"Container.Update(plugin://{ADDON_ID}/"
                    f"?action={self.browse_artist_everything.__name__}"
                    f"&artistid={track['artistid']})",
                )
            )

            if track["artistid"] in followed_artists:
                context_items.append(
                    (
                        self.__addon.getLocalizedString(UNFOLLOW_ARTIST_STR_ID),
                        f"RunPlugin(plugin://{ADDON_ID}/"
                        f"?action={self.unfollow_artist.__name__}"
                        f"&artistid={track['artistid']})",
                    )
                )
            else:
                context_items.append(
                    (
                        self.__addon.getLocalizedString(FOLLOW_ARTIST_STR_ID),
                        f"RunPlugin(plugin://{ADDON_ID}/"
                        f"?action={self.follow_artist.__name__}&artistid={track['artistid']})",
                    )
                )

            context_items.append(
                (
                    self.__addon.getLocalizedString(RELATED_ARTISTS_STR_ID),
                    f"Container.Update(plugin://{ADDON_ID}/"
                    f"?action={self.related_artists.__name__}&artistid={track['artistid']})",
                )
            )

        return context_items

    def __prepare_album_listitems(
        self, album_ids: List[str] = None, albums: List[Dict[str, Any]] = None
    ) -> List[Dict[str, Any]]:
        if albums is None:
            albums: List[Dict[str, Any]] = []
        if album_ids is None:
            album_ids = []
        if not albums and album_ids:
            # Get full info in chunks of 20.
            for chunk in get_chunks(album_ids, 20):
                albums += self.__spotipy.albums(chunk, market=self.__user_country)["albums"]

        # process listing
        for track in albums:
            if track.get("images"):
                track["thumb"] = track["images"][0]["url"]
            else:
                track["thumb"] = "DefaultMusicAlbums.png"

            track["url"] = self.__build_url(
                {"action": self.browse_album.__name__, "albumid": track["id"]}
            )

            artists = []
            for artist in track["artists"]:
                artists.append(artist["name"])
            track["artist"] = " / ".join(artists)
            # not in the albums of artists, see browse_artist_albums
            track["genre"] = " / ".join(track.get("genres", []))
            track["year"] = int((track.get("release_date") or "0").split("-")[0])
            track["rating"] = str(self.__get_track_rating(track.get("popularity", 0)))
            track["artistid"] = track["artists"][0]["id"]

        return albums

    def __get_album_track_context_menu_items(
        self, track, saved_albums: Set[str]
    ) -> List[Tuple[str, str]]:
        context_items = [
            (
                self.__addon.getLocalizedString(REFRESH_LISTING_STR_ID),
                f"RunPlugin(plugin://{ADDON_ID}/" f"?action={self.refresh_listing.__name__})",
            ),
            (
                xbmc.getLocalizedString(KODI_BROWSE_STR_ID),
                f"Container.Update(plugin://{ADDON_ID}/"
                f"?action={self.browse_album.__name__}&albumid={track['id']})",
            ),
            (
                self.__addon.getLocalizedString(ARTIST_TOP_TRACKS_STR_ID),
                f"Container.Update(plugin://{ADDON_ID}/"
                f"?action={self.artist_top_tracks.__name__}&artistid={track['artistid']})",
            ),
            (
                self.__addon.getLocalizedString(EVERYTHING_FOR_ARTIST_STR_ID),
                f"Container.Update(plugin://{ADDON_ID}/"
                f"?action={self.browse_artist_everything.__name__}&artistid={track['artistid']})",
            ),
            (
                self.__addon.getLocalizedString(RELATED_ARTISTS_STR_ID),
                f"Container.Update(plugin://{ADDON_ID}/"
                f"?action={self.related_artists.__name__}&artistid={track['artistid']})",
            ),
        ]

        if track["id"] in saved_albums:
            context_items.append(
                (
                    self.__addon.getLocalizedString(REMOVE_TRACKS_FROM_MY_MUSIC_STR_ID),
                    f"RunPlugin(plugin://{ADDON_ID}/"
                    f"?action={self.remove_album.__name__}&albumid={track['id']})",
                )
            )
        else:
            context_items.append(
                (
                    self.__addon.getLocalizedString(SAVE_TRACKS_TO_MY_MUSIC_STR_ID),
                    f"RunPlugin(plugin://{ADDON_ID}/"
                    f"?action={self.save_album.__name__}&albumid={track['id']})",
                )
            )

        return context_items

    def __add_album_listitems(
        self, albums: List[Dict[str, Any]], append_artist_to_label: bool = False
    ) -> None:
        saved_album_ids = set(self.__get_saved_album_ids())

        # Process listing.
        for track in albums:
            label = self.__get_track_name(track, append_artist_to_label)

            li = xbmcgui.ListItem(label, path=track["url"], offscreen=True)
            info_labels = {
                "title": track["name"],
                "genre": track["genre"],
                "year": track["year"],
                "album": track["name"],
                "artist": track["artist"],
                "rating": track["rating"],
            }
            li.setInfo(type="Music", infoLabels=info_labels)
            li.setArt({"thumb": track["thumb"]})
            li.setProperty("do_not_analyze", "true")
            li.setProperty("IsPlayable", "false")
            li.addContextMenuItems(
                self.__get_album_track_context_menu_items(track, saved_album_ids), True
            )
            xbmcplugin.addDirectoryItem(
                handle=self.__addon_handle, url=track["url"], listitem=li, isFolder=True
            )

    def __prepare_artist_listitems(self, artists: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        for artist in artists:
            if not artist:
                return []
            if artist.get("artist"):
                artist = artist["artist"]
            if artist.get("images"):
                artist["thumb"] = artist["images"][0]["url"]
            else:
                artist["thumb"] = "DefaultMusicArtists.png"

            artist["url"] = self.__build_url(
                {
                    "action": self.browse_artist_just_albums_and_singles.__name__,
                    "artistid": artist["id"],
                }
            )

            artist["genre"] = " / ".join(artist["genres"])
            artist["rating"] = str(self.__get_track_rating(artist["popularity"]))
            artist["followerslabel"] = f"{artist['followers']['total']} followers"

        return artists

    def __get_artist_context_menu_items(
        self, artist, followed_artists: Set[str]
    ) -> List[Tuple[str, str]]:
        context_items = [
            (
                xbmc.getLocalizedString(ALL_ALBUMS_AND_SINGLES_FOR_ARTIST_STR_ID),
                f"Container.Update({artist['url']})",
            ),
            (
                self.__addon.getLocalizedString(ALL_ALBUMS_FOR_ARTIST_STR_ID),
                f"Container.Update(plugin://{ADDON_ID}/"
                f"?action={self.browse_artist_just_albums.__name__}&artistid={artist['id']})",
            ),
            (
                self.__addon.getLocalizedString(ALL_SINGLES_FOR_ARTIST_STR_ID),
                f"Container.Update(plugin://{ADDON_ID}/"
                f"?action={self.browse_artist_just_singles.__name__}&artistid={artist['id']})",
            ),
            (
                self.__addon.getLocalizedString(ALL_APPEARS_ON_FOR_ARTIST_STR_ID),
                f"Container.Update(plugin://{ADDON_ID}/"
                f"?action={self.browse_artist_just_appears_on.__name__}&artistid={artist['id']})",
            ),
            (
                self.__addon.getLocalizedString(ARTIST_TOP_TRACKS_STR_ID),
                f"Container.Update(plugin://{ADDON_ID}/"
                f"?action={self.artist_top_tracks.__name__}&artistid={artist['id']})",
            ),
        ]

        if artist["id"] in followed_artists:
            context_items.append(
                (
                    self.__addon.getLocalizedString(UNFOLLOW_ARTIST_STR_ID),
                    f"RunPlugin(plugin://{ADDON_ID}/"
                    f"?action={self.unfollow_artist.__name__}&artistid={artist['id']})",
                )
            )
        else:
            context_items.append(
                (
                    self.__addon.getLocalizedString(FOLLOW_ARTIST_STR_ID),
                    f"RunPlugin(plugin://{ADDON_ID}/"
                    f"?action={self.follow_artist.__name__}&artistid={artist['id']})",
                )
            )

        context_items.append(
            (
                self.__addon.getLocalizedString(RELATED_ARTISTS_STR_ID),
                f"Container.Update(plugin://{ADDON_ID}/"
                f"?action={self.related_artists.__name__}&artistid={artist['id']})",
            )
        )

        return context_items

    def __add_artist_listitems(self, artists: List[Dict[str, Any]]) -> None:
        followed_artist_ids = self.__get_followed_artist_ids()
        for item in artists:
            li = xbmcgui.ListItem(item["name"], path=item["url"], offscreen=True)
            info_labels = {
                "title": item["name"],
                "genre": item["genre"],
                "artist": item["name"],
                "rating": item["rating"],
            }
            li.setInfo(type="Music", infoLabels=info_labels)
            li.setArt({"thumb": item["thumb"]})
            li.setProperty("do_not_analyze", "true")
            li.setProperty("IsPlayable", "false")
            li.setLabel2(item["followerslabel"])
            li.addContextMenuItems(
                self.__get_artist_context_menu_items(item, followed_artist_ids), True
            )
            xbmcplugin.addDirectoryItem(
                handle=self.__addon_handle,
                url=item["url"],
                listitem=li,
                isFolder=True,
                totalItems=len(artists),
            )

    def __prepare_playlist_listitems(self, playlists: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        playlists2 = []

        for playlist in playlists:
            if not playlist:
                continue

            if playlist.get("images"):
                playlist["thumb"] = playlist["images"][0]["url"]
            else:
                playlist["thumb"] = "DefaultMusicAlbums.png"

            params = {
                "action": self.browse_playlist.__name__,
                "playlistid": playlist["id"],
                "ownerid": playlist["owner"]["id"],
            }
            if playlist.get("snapshot_id"):
                params["snapshot"] = playlist["snapshot_id"]
                # e.g. to list the end of the playlist without requesting its length
                params["total"] = str((playlist.get("tracks") or {}).get("total") or 0)
            playlist["url"] = self.__build_url(params)

            playlists2.append(playlist)

        return playlists2

    def __get_playlist_context_menu_items(
        self, playlist, followed_playlists: Set[str]
    ) -> List[Tuple[str, str]]:
        contextitems = [
            (
                xbmc.getLocalizedString(KODI_PLAY_STR_ID),
                f"RunPlugin(plugin://{ADDON_ID}/"
                f"?action={self.play_playlist.__name__}&playlistid={playlist['id']}"
                f"&ownerid={playlist['owner']['id']}"
                # some playlists, e.g. of categories, have no snapshot id (None)
                f"&snapshot={urllib.parse.quote(playlist.get('snapshot_id') or '')})",
            ),
            (
                self.__addon.getLocalizedString(REFRESH_LISTING_STR_ID),
                f"RunPlugin(plugin://{ADDON_ID}/" f"?action={self.refresh_listing.__name__})",
            ),
        ]

        if playlist["owner"]["id"] != self.__userid and playlist["id"] in followed_playlists:
            contextitems.append(
                (
                    self.__addon.getLocalizedString(UNFOLLOW_PLAYLIST_STR_ID),
                    f"RunPlugin(plugin://{ADDON_ID}/"
                    f"?action={self.unfollow_playlist.__name__}&playlistid={playlist['id']}"
                    f"&ownerid={playlist['owner']['id']})",
                )
            )
        elif playlist["owner"]["id"] != self.__userid:
            contextitems.append(
                (
                    self.__addon.getLocalizedString(FOLLOW_PLAYLIST_STR_ID),
                    f"RunPlugin(plugin://{ADDON_ID}/"
                    f"?action={self.follow_playlist.__name__}&playlistid={playlist['id']}"
                    f"&ownerid={playlist['owner']['id']})",
                )
            )

        return contextitems

    def __add_liked_songs_listitem(self) -> None:
        """The saved tracks, shown like a playlist"""
        label = self.__addon.getLocalizedString(LIKED_SONGS_STR_ID)
        url = f"plugin://{ADDON_ID}/?action={self.browse_saved_tracks.__name__}"
        li = xbmcgui.ListItem(label, path=url, offscreen=True)
        li.setProperty("do_not_analyze", "true")
        li.setProperty("IsPlayable", "false")
        li.setInfo(type="Music", infoLabels={"title": label})
        li.setArt(
            {
                "fanart": os.path.join(self.__addon_icon_path, "fanart.jpg"),
                "thumb": os.path.join(self.__addon_icon_path, LIKED_SONGS_COVER),
            }
        )
        xbmcplugin.addDirectoryItem(handle=self.__addon_handle, url=url, listitem=li, isFolder=True)

    def __add_playlist_listitems(self, playlists: List[Dict[str, Any]]) -> None:
        followed_playlist_ids = set(self.__get_curuser_playlistids())
        for item in playlists:
            li = xbmcgui.ListItem(item["name"], path=item["url"], offscreen=True)
            li.setProperty("do_not_analyze", "true")
            li.setProperty("IsPlayable", "false")
            # Without an info tag, JSON-RPC (used by the TV interface) returns
            # an empty label. The owner is shown as the playlist's "artist".
            li.setInfo(
                type="Music",
                infoLabels={
                    "title": item["name"],
                    "artist": item.get("owner", {}).get("display_name") or "",
                },
            )

            li.addContextMenuItems(
                self.__get_playlist_context_menu_items(item, followed_playlist_ids), True
            )
            li.setArt(
                {
                    "fanart": os.path.join(self.__addon_icon_path, "fanart.jpg"),
                    "thumb": item["thumb"],
                }
            )
            xbmcplugin.addDirectoryItem(
                handle=self.__addon_handle, url=item["url"], listitem=li, isFolder=True
            )

    def browse_artist_everything(self) -> None:
        self.browse_artist_albums(album_type="album,single,appears_on,compilation")

    def browse_artist_just_albums(self) -> None:
        self.browse_artist_albums(album_type="album,compilation")

    def browse_artist_just_singles(self) -> None:
        self.browse_artist_albums(album_type="single")

    def browse_artist_just_albums_and_singles(self) -> None:
        self.browse_artist_albums(album_type="album,single")

    def browse_artist_just_compilations(self) -> None:
        self.browse_artist_albums(album_type="compilation")

    def browse_artist_just_appears_on(self) -> None:
        self.browse_artist_albums(album_type="appears_on")

    def __get_artist_albums(self, album_type: str) -> List[Dict[str, Any]]:
        """
        The albums of an artist as listed, which has all that is shown. They were
        fetched again in full, in chunks of 20 with the throttled shared client
        id, which only added genres (always empty now) and popularity.
        """
        cache_str = f"spotify.artistalbums.{self.__artist_id}.{album_type}.{self.__user_country}"
        checksum = self.__cache_checksum()
        albums = self.cache.get(cache_str, checksum=checksum)
        if albums:
            return albums

        def fetch() -> List[Dict[str, Any]]:
            result = self.__spotipy.artist_albums(
                self.__artist_id,
                album_type=album_type,
                country=self.__user_country,
                limit=50,
                offset=0,
            )
            items = result["items"]
            while result["total"] > len(items):
                page = self.__spotipy.artist_albums(
                    self.__artist_id,
                    album_type=album_type,
                    country=self.__user_country,
                    limit=50,
                    offset=len(items),
                )["items"]
                if not page:
                    break
                items += page
            return self.__prepare_album_listitems(albums=[album for album in items if album])

        return self.__get_fresh_or_stale(
            cache_str, checksum, fetch, BROWSE_CACHE_EXPIRATION, keep_stale_copy=True
        )

    def browse_artist_albums(self, album_type: str) -> None:
        xbmcplugin.setContent(self.__addon_handle, "albums")
        xbmcplugin.setProperty(
            self.__addon_handle, "FolderName", xbmc.getLocalizedString(KODI_ALBUMS_STR_ID)
        )
        albums = self.__get_artist_albums(album_type)
        self.__add_album_listitems(albums)
        xbmcplugin.addSortMethod(self.__addon_handle, xbmcplugin.SORT_METHOD_VIDEO_YEAR)
        xbmcplugin.addSortMethod(self.__addon_handle, xbmcplugin.SORT_METHOD_ALBUM_IGNORE_THE)
        xbmcplugin.addSortMethod(self.__addon_handle, xbmcplugin.SORT_METHOD_SONG_RATING)
        xbmcplugin.addSortMethod(self.__addon_handle, xbmcplugin.SORT_METHOD_UNSORTED)
        xbmcplugin.endOfDirectory(handle=self.__addon_handle)
        if self.default_view_albums:
            xbmc.executebuiltin(f"Container.SetViewMode({self.default_view_albums})")

    def __get_saved_album_ids(self) -> List[str]:
        cache_str = f"spotify-savedalbumids.{self.__userid}"
        total, stale = self.__get_library_list_total(
            "saved_albums",
            lambda: self.__spotipy.current_user_saved_albums(limit=1, offset=0)["total"],
            cache_str,
        )
        if total is None:
            return stale
        checksum = self.__library_checksum(total)
        album_ids = self.cache.get(cache_str, checksum=checksum)
        if album_ids:
            cache_log(f'Retrieved {len(album_ids)} cached album ids for user "{self.__userid}".')
            return album_ids

        album_ids = self.__get_fresh_or_stale(
            cache_str,
            checksum,
            lambda: [album["id"] for album in self.__fetch_saved_albums(total)],
        )
        cache_log(f'Retrieved {_get_len(album_ids)} UNCACHED album ids for user "{self.__userid}".')

        return album_ids

    def __fetch_saved_albums(self, total: int) -> List[Dict[str, Any]]:
        # The saved albums come as full album objects, 50 per request. Keep them for
        # __get_saved_albums, so they are not fetched again in chunks of 20.
        albums = []
        for offset in range(0, total, 50):
            page = self.__spotipy.current_user_saved_albums(limit=50, offset=offset)["items"]
            if not page:
                break
            albums += [item["album"] for item in page if item.get("album")]
        self.__fetched_saved_albums = albums
        self.__cache_albums(albums)
        return albums

    def __cache_saved_albums(self) -> None:
        """
        Caches the saved albums for __get_album once per library version, also
        when the list of saved albums itself came from the cache.
        """
        album_ids = self.__get_saved_album_ids()
        cache_str = f"spotify.savedalbums.albumscached.{self.__userid}"
        checksum = self.__library_checksum(len(album_ids))
        if self.__fetched_saved_albums is None and self.cache.get(cache_str, checksum=checksum):
            return
        if self.__fetched_saved_albums is None:
            self.__fetch_saved_albums(len(album_ids))
        self.cache.set(cache_str, True, checksum=checksum, expiration=ALBUM_CACHE_EXPIRATION)

    def __cache_albums(self, albums: List[Dict[str, Any]]) -> None:
        """
        Full album objects for __get_album, so that saved albums open without
        asking Spotify. Not in the memory cache, which would keep every album.
        """
        checksum = self.__addon.getSetting("cache_checksum")
        enable_mem_cache = self.cache.enable_mem_cache
        self.cache.enable_mem_cache = False
        try:
            for album in albums:
                if album.get("id") and album.get("tracks"):
                    self.cache.set(
                        f"spotify.album.{album['id']}",
                        album,
                        checksum=checksum,
                        expiration=ALBUM_CACHE_EXPIRATION,
                    )
        finally:
            self.cache.enable_mem_cache = enable_mem_cache

    def __get_saved_albums(self) -> List[Dict[str, Any]]:
        album_ids = self.__get_saved_album_ids()
        cache_str = f"spotify.savedalbums.{self.__userid}"
        checksum = self.__library_checksum(len(album_ids))
        albums = self.cache.get(cache_str, checksum=checksum)
        if albums:
            cache_log(f'Retrieved {len(albums)} cached albums for user "{self.__userid}".')
        else:

            def fetch() -> List[Dict[str, Any]]:
                full_albums = self.__fetched_saved_albums
                if full_albums is None:
                    full_albums = self.__fetch_saved_albums(len(album_ids))
                return self.__prepare_album_listitems(albums=full_albums)

            albums = self.__get_fresh_or_stale(cache_str, checksum, fetch)
            cache_log(f'Retrieved {_get_len(albums)} UNCACHED albums for user "{self.__userid}".')
        return albums

    def browse_saved_albums(self) -> None:
        xbmcplugin.setContent(self.__addon_handle, "albums")
        xbmcplugin.setProperty(
            self.__addon_handle, "FolderName", xbmc.getLocalizedString(KODI_ALBUMS_STR_ID)
        )
        albums = self.__get_saved_albums()
        self.__add_album_listitems(albums, True)
        xbmcplugin.addSortMethod(self.__addon_handle, xbmcplugin.SORT_METHOD_ALBUM_IGNORE_THE)
        xbmcplugin.addSortMethod(self.__addon_handle, xbmcplugin.SORT_METHOD_VIDEO_YEAR)
        xbmcplugin.addSortMethod(self.__addon_handle, xbmcplugin.SORT_METHOD_SONG_RATING)
        xbmcplugin.addSortMethod(self.__addon_handle, xbmcplugin.SORT_METHOD_UNSORTED)
        xbmcplugin.endOfDirectory(handle=self.__addon_handle)
        xbmcplugin.setContent(self.__addon_handle, "albums")
        if self.default_view_albums:
            xbmc.executebuiltin(f"Container.SetViewMode({self.default_view_albums})")

    def __get_saved_track_ids(self) -> List[str]:
        cache_str = f"spotify.savedtracksids.{self.__userid}"
        total, stale = self.__get_library_list_total(
            "saved_tracks",
            lambda: self.__spotipy.current_user_saved_tracks(
                limit=1, offset=0, market=self.__user_country
            )["total"],
            cache_str,
        )
        if total is None:
            return stale
        checksum = self.__library_checksum(total)
        track_ids = self.cache.get(cache_str, checksum=checksum)
        if track_ids:
            cache_log(
                f'Retrieved {len(track_ids)} cached saved track ids for user "{self.__userid}".'
            )
            return track_ids

        # Get from api.
        track_ids = self.__get_fresh_or_stale(
            cache_str,
            checksum,
            lambda: [track["id"] for track in self.__fetch_saved_tracks(total)],
        )
        cache_log(
            f'Retrieved {_get_len(track_ids)} UNCACHED saved track ids for user "{self.__userid}".'
        )

        return track_ids

    def __fetch_saved_tracks(self, total: int) -> List[Dict[str, Any]]:
        # The saved tracks come as full track objects, 50 per request. Keep them for
        # __get_saved_tracks, so they are not fetched again in chunks of 20.
        tracks = []
        for offset in range(0, total, 50):
            page = self.__spotipy.current_user_saved_tracks(
                limit=50, offset=offset, market=self.__user_country
            )["items"]
            if not page:
                break
            tracks += [item["track"] for item in page if item.get("track")]
        self.__fetched_saved_tracks = tracks
        return tracks

    def __get_saved_tracks(self):
        # Get from cache first.
        track_ids = self.__get_saved_track_ids()
        cache_str = f"spotify.savedtracks.{self.__userid}"

        checksum = self.__library_checksum(len(track_ids))
        tracks = self.cache.get(cache_str, checksum=checksum)
        if tracks:
            cache_log(f'Retrieved {len(tracks)} cached saved tracks for user "{self.__userid}".')
        else:
            # Get from api.

            def fetch() -> List[Dict[str, Any]]:
                full_tracks = self.__fetched_saved_tracks
                if full_tracks is None:
                    full_tracks = self.__fetch_saved_tracks(len(track_ids))
                return self.__prepare_track_listitems(tracks=full_tracks)

            tracks = self.__get_fresh_or_stale(cache_str, checksum, fetch)
            cache_log(
                f'Retrieved {_get_len(tracks)} UNCACHED saved tracks for user "{self.__userid}".'
            )

        return tracks

    def browse_saved_tracks(self) -> None:
        xbmcplugin.setContent(self.__addon_handle, "songs")
        xbmcplugin.setProperty(
            self.__addon_handle, "FolderName", self.__addon.getLocalizedString(LIKED_SONGS_STR_ID)
        )
        tracks = self.__get_saved_tracks()
        self.__add_track_listitems(tracks, True)
        xbmcplugin.addSortMethod(self.__addon_handle, xbmcplugin.SORT_METHOD_UNSORTED)
        xbmcplugin.endOfDirectory(handle=self.__addon_handle)
        if self.default_view_songs:
            xbmc.executebuiltin(f"Container.SetViewMode({self.default_view_songs})")

    def __get_saved_artists(self) -> List[Dict[str, Any]]:
        saved_albums = self.__get_saved_albums()
        followed_artists = self.__get_followed_artists()
        cache_str = f"spotify.savedartists.{self.__userid}"
        checksum = self.__library_checksum(f"{len(saved_albums)}-{len(followed_artists)}")
        artists = self.cache.get(cache_str, checksum=checksum)
        if artists:
            cache_log(f'Retrieved {len(artists)} cached saved artists for user "{self.__userid}".')
        else:

            def fetch() -> List[Dict[str, Any]]:
                all_artist_ids = []
                result = []
                # extract the artists from all saved albums
                for item in saved_albums:
                    for artist in item["artists"]:
                        if artist["id"] not in all_artist_ids:
                            all_artist_ids.append(artist["id"])
                for chunk in get_chunks(all_artist_ids, 50):
                    result += self.__prepare_artist_listitems(
                        self.__spotipy.artists(chunk)["artists"]
                    )
                # append artists that are followed
                for artist in followed_artists:
                    if not artist["id"] in all_artist_ids:
                        result.append(artist)
                return result

            artists = self.__get_fresh_or_stale(cache_str, checksum, fetch)
            cache_log(
                f'Retrieved {_get_len(artists)} UNCACHED saved artists for user "{self.__userid}".'
            )

        return artists

    def browse_saved_artists(self) -> None:
        xbmcplugin.setContent(self.__addon_handle, "artists")
        xbmcplugin.setProperty(
            self.__addon_handle, "FolderName", xbmc.getLocalizedString(KODI_ARTISTS_STR_ID)
        )
        artists = self.__get_saved_artists()
        self.__add_artist_listitems(artists)
        xbmcplugin.addSortMethod(self.__addon_handle, xbmcplugin.SORT_METHOD_TITLE)
        xbmcplugin.endOfDirectory(handle=self.__addon_handle)
        if self.default_view_artists:
            xbmc.executebuiltin(f"Container.SetViewMode({self.default_view_artists})")

    def __get_followed_artists(self) -> List[Dict[str, Any]]:
        cache_str = f"spotify.followedartists.{self.__userid}"
        total, stale = self.__get_library_list_total(
            "followed_artists",
            lambda: self.__spotipy.current_user_followed_artists(limit=1)["artists"]["total"],
            cache_str,
        )
        if total is None:
            return stale
        checksum = self.__library_checksum(total)

        cached_artists = self.cache.get(cache_str, checksum=checksum)
        if cached_artists:
            artists = cached_artists
            cache_log(
                f'Retrieved {len(artists)} cached followed artists for user "{self.__userid}".'
            )
        else:

            def fetch() -> List[Dict[str, Any]]:
                result = self.__spotipy.current_user_followed_artists(limit=50)
                items = result["artists"]["items"]
                after = result["artists"]["cursors"]["after"]
                while result["artists"]["total"] > len(items) and after:
                    result = self.__spotipy.current_user_followed_artists(limit=50, after=after)
                    if not result["artists"]["items"]:
                        break
                    items += result["artists"]["items"]
                    after = result["artists"]["cursors"]["after"]
                return self.__prepare_artist_listitems(items)

            artists = self.__get_fresh_or_stale(cache_str, checksum, fetch)
            cache_log(
                f'Retrieved {_get_len(artists)} UNCACHED followed artists for user "{self.__userid}".'
            )

        return artists

    def __get_followed_artist_ids(self) -> Set[str]:
        return {artist["id"] for artist in self.__get_followed_artists()}

    def browse_followed_artists(self) -> None:
        xbmcplugin.setContent(self.__addon_handle, "artists")
        xbmcplugin.setProperty(
            self.__addon_handle, "FolderName", xbmc.getLocalizedString(KODI_ARTISTS_STR_ID)
        )
        artists = self.__get_followed_artists()
        self.__add_artist_listitems(artists)
        xbmcplugin.addSortMethod(self.__addon_handle, xbmcplugin.SORT_METHOD_TITLE)
        xbmcplugin.endOfDirectory(handle=self.__addon_handle)
        if self.default_view_artists:
            xbmc.executebuiltin(f"Container.SetViewMode({self.default_view_artists})")

    def search_artists(self) -> None:
        xbmcplugin.setContent(self.__addon_handle, "artists")
        xbmcplugin.setProperty(
            self.__addon_handle, "FolderName", xbmc.getLocalizedString(KODI_ARTISTS_STR_ID)
        )

        result = self.__spotipy.search(
            q=f"artist:{self.__artist_id}",
            type="artist",
            limit=self.__limit,
            offset=self.__offset,
            market=self.__user_country,
        )

        artists = self.__prepare_artist_listitems(result["artists"]["items"])
        self.__add_artist_listitems(artists)
        self.__add_next_button(result["artists"]["total"])

        xbmcplugin.addSortMethod(self.__addon_handle, xbmcplugin.SORT_METHOD_UNSORTED)
        xbmcplugin.endOfDirectory(handle=self.__addon_handle)

        if self.default_view_artists:
            xbmc.executebuiltin(f"Container.SetViewMode({self.default_view_artists})")

    def search_tracks(self) -> None:
        xbmcplugin.setContent(self.__addon_handle, "songs")
        xbmcplugin.setProperty(
            self.__addon_handle, "FolderName", xbmc.getLocalizedString(KODI_SONGS_STR_ID)
        )

        result = self.__spotipy.search(
            q=f"track:{self.__track_id}",
            type="track",
            limit=self.__limit,
            offset=self.__offset,
            market=self.__user_country,
        )

        tracks = self.__prepare_track_listitems(tracks=result["tracks"]["items"])
        self.__add_track_listitems(tracks, True)
        self.__add_next_button(result["tracks"]["total"])

        xbmcplugin.addSortMethod(self.__addon_handle, xbmcplugin.SORT_METHOD_UNSORTED)
        xbmcplugin.endOfDirectory(handle=self.__addon_handle)

        if self.default_view_songs:
            xbmc.executebuiltin(f"Container.SetViewMode({self.default_view_songs})")

    def search_albums(self) -> None:
        xbmcplugin.setContent(self.__addon_handle, "albums")
        xbmcplugin.setProperty(
            self.__addon_handle, "FolderName", xbmc.getLocalizedString(KODI_ALBUMS_STR_ID)
        )

        result = self.__spotipy.search(
            q=f"album:{self.__album_id}",
            type="album",
            limit=self.__limit,
            offset=self.__offset,
            market=self.__user_country,
        )

        # as listed, see __get_artist_albums
        albums = self.__prepare_album_listitems(
            albums=[album for album in result["albums"]["items"] if album]
        )
        self.__add_album_listitems(albums, True)
        self.__add_next_button(result["albums"]["total"])

        xbmcplugin.addSortMethod(self.__addon_handle, xbmcplugin.SORT_METHOD_UNSORTED)
        xbmcplugin.endOfDirectory(handle=self.__addon_handle)

        if self.default_view_albums:
            xbmc.executebuiltin(f"Container.SetViewMode({self.default_view_albums})")

    def search_playlists(self) -> None:
        xbmcplugin.setContent(self.__addon_handle, "files")

        result = self.__spotipy.search(
            q=self.__playlist_id,
            type="playlist",
            limit=self.__limit,
            offset=self.__offset,
            market=self.__user_country,
        )

        log_msg(result)
        xbmcplugin.setProperty(
            self.__addon_handle, "FolderName", xbmc.getLocalizedString(KODI_PLAYLISTS_STR_ID)
        )
        playlists = self.__prepare_playlist_listitems(result["playlists"]["items"])
        self.__add_playlist_listitems(playlists)
        self.__add_next_button(result["playlists"]["total"])
        xbmcplugin.endOfDirectory(handle=self.__addon_handle)

        if self.default_view_playlists:
            xbmc.executebuiltin(f"Container.SetViewMode({self.default_view_playlists})")

    def search(self) -> None:
        xbmcplugin.setContent(self.__addon_handle, "files")
        xbmcplugin.setPluginCategory(
            self.__addon_handle, xbmc.getLocalizedString(KODI_SEARCH_RESULTS_STR_ID)
        )

        kb = xbmc.Keyboard("", xbmc.getLocalizedString(KODI_ENTER_SEARCH_STRING_STR_ID))
        kb.doModal()
        if kb.isConfirmed():
            value = kb.getText()
            items = []
            result = self.__spotipy.search(
                q=f"{value}",
                type="artist,album,track,playlist",
                limit=1,
                market=self.__user_country,
            )
            items.append(
                (
                    f"{xbmc.getLocalizedString(KODI_ARTISTS_STR_ID)}"
                    f" ({result['artists']['total']})",
                    f"plugin://{ADDON_ID}/"
                    f"?action={self.search_artists.__name__}&artistid={value}",
                )
            )
            items.append(
                (
                    f"{xbmc.getLocalizedString(KODI_PLAYLISTS_STR_ID)}"
                    f" ({result['playlists']['total']})",
                    f"plugin://{ADDON_ID}/"
                    f"?action={self.search_playlists.__name__}&playlistid={value}",
                )
            )
            items.append(
                (
                    f"{xbmc.getLocalizedString(KODI_ALBUMS_STR_ID)} ({result['albums']['total']})",
                    f"plugin://{ADDON_ID}/"
                    f"?action={self.search_albums.__name__}&albumid={value}",
                )
            )
            items.append(
                (
                    f"{xbmc.getLocalizedString(KODI_SONGS_STR_ID)} ({result['tracks']['total']})",
                    f"plugin://{ADDON_ID}/"
                    f"?action={self.search_tracks.__name__}&trackid={value}",
                )
            )
            for item in items:
                li = xbmcgui.ListItem(item[0], path=item[1])
                li.setProperty("do_not_analyze", "true")
                li.setProperty("IsPlayable", "false")
                li.addContextMenuItems([], True)
                xbmcplugin.addDirectoryItem(
                    handle=self.__addon_handle, url=item[1], listitem=li, isFolder=True
                )

        xbmcplugin.endOfDirectory(handle=self.__addon_handle)

    def __add_next_button(self, list_total: int) -> None:
        # Adds a next button if needed.
        if list_total > self.__offset + self.__limit:
            params = {key: value[0] for key, value in self.__params.items()}
            params["offset"] = str(self.__offset + self.__limit)
            url = f"plugin://{ADDON_ID}/?{urllib.parse.urlencode(params)}"

            li = xbmcgui.ListItem(xbmc.getLocalizedString(KODI_NEXT_PAGE_STR_ID), path=url)
            li.setProperty("do_not_analyze", "true")
            li.setProperty("IsPlayable", "false")

            xbmcplugin.addDirectoryItem(
                handle=self.__addon_handle, url=url, listitem=li, isFolder=True
            )

    def __precache_library(self) -> None:
        if self.__win.getProperty(PRECACHED_PROPERTY) or self.__is_rate_limited():
            return
        monitor = xbmc.Monitor()
        self.__win.setProperty(PRECACHED_PROPERTY, "busy")
        # playlists are preloaded paced, in the background
        utils.start_preloading_playlists()
        # Background work must not wait for Spotify's rate limit, the waiting
        # would use up the requests the user's own clicks need.
        finished = False
        try:
            with self.__impatient_spotipy():
                for step in (
                    self.__get_saved_albums,
                    self.__cache_saved_albums,
                    self.__get_saved_artists,
                ):
                    step()
                    if monitor.abortRequested():
                        return
                self.__get_saved_tracks()
            finished = True
        except SpotifyException as exc:
            if exc.http_status != 429:
                raise
            self.__set_rate_limited("preloading the library", exc)
        finally:
            # if not finished, the next visit of the main menu tries again
            self.__win.setProperty(PRECACHED_PROPERTY, "done" if finished else "")
