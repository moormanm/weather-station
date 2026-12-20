import importlib.util
import io
import json
import math
import os
import pathlib
import runpy
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from configparser import ConfigParser
from unittest.mock import MagicMock, patch


def _read_test_config(config, path):
    config.read_dict({
        "LOCATION": {"LATITUDE": "39.46694", "LONGITUDE": "-77.40687", "NAME": "Frederick, MD"},
        "FEATURES": {},
    })


with (
    patch("pathlib.Path.exists", return_value=True),
    patch("configparser.ConfigParser.read", _read_test_config),
    patch("os.makedirs"),
):
    import weather_station as ws


class DeploymentSettingsTests(unittest.TestCase):
    def setUp(self):
        self.config = ConfigParser()
        _read_test_config(self.config, None)
        self.config.read_dict({
            "GENERAL": {"DEPLOYMENT_ID": "test-station", "SELF_UPDATE_INTERVAL_S": "21600"},
            "FEATURES": {"HOURLY_FORECAST": "false", "POTOMAC": "true"},
        })

    def apply_remote(self, data):
        response = MagicMock()
        response.__enter__.return_value.read.return_value = data
        with patch.object(ws.urllib.request, "urlopen", return_value=response) as fetch:
            merged = ws._apply_deployment_settings(self.config)
        fetch.assert_called_once_with(
            "https://raw.githubusercontent.com/moormanm/weather-station/main/"
            "deployments/test-station.ini",
            timeout=5,
        )
        return merged

    def test_partial_overrides_keep_local_values_and_deployment_id(self):
        merged = self.apply_remote(
            b"[LOCATION]\nNAME=Remote station\n"
            b"[FEATURES]\nHOURLY_FORECAST=true\n"
            b"[GENERAL]\nDEPLOYMENT_ID=other-station\nSELF_UPDATE_INTERVAL_S=3600\n"
        )
        self.assertEqual(merged.get("LOCATION", "NAME"), "Remote station")
        self.assertEqual(merged.getfloat("LOCATION", "LATITUDE"), 39.46694)
        self.assertTrue(merged.getboolean("FEATURES", "HOURLY_FORECAST"))
        self.assertTrue(merged.getboolean("FEATURES", "POTOMAC"))
        self.assertEqual(merged.get("GENERAL", "DEPLOYMENT_ID"), "test-station")
        self.assertEqual(merged.getint("GENERAL", "SELF_UPDATE_INTERVAL_S"), 3600)
        self.assertEqual(self.config.get("LOCATION", "NAME"), "Frederick, MD")
        self.assertFalse(self.config.getboolean("FEATURES", "HOURLY_FORECAST"))

    def test_disabled_or_invalid_id_does_not_make_a_request(self):
        for deployment_id in ("", "../other", "a/b", "a?b", "a" * 129):
            with self.subTest(deployment_id=deployment_id):
                self.config.set("GENERAL", "DEPLOYMENT_ID", deployment_id)
                with patch.object(ws.urllib.request, "urlopen") as fetch:
                    self.assertIs(ws._apply_deployment_settings(self.config), self.config)
                fetch.assert_not_called()

    def test_network_errors_use_local_settings(self):
        for error in (
            TimeoutError("Connection timed out"),
            ws.urllib.error.URLError("Offline"),
            ws.urllib.error.HTTPError("url", 404, "Not found", {}, None),
        ):
            if isinstance(error, ws.urllib.error.HTTPError):
                self.addCleanup(error.close)
            with self.subTest(error=error), patch.object(
                ws.urllib.request, "urlopen", side_effect=error
            ):
                self.assertIs(ws._apply_deployment_settings(self.config), self.config)

    def test_invalid_remote_settings_are_not_partially_applied(self):
        for data in (
            b"not an INI file",
            b"\xff",
            b"x" * 65537,
            b"[LOCATION]\nNAME=Remote\nLATITUDE=nan\n",
            b"[LOCATION]\nLONGITUDE=181\n",
            b"[LOCATION]\nMAP_LAT=91\n",
            b"[LOCATION]\nNAME=\n",
            b"[FEATURES]\nSUNTIME=invalid\n",
            b"[GENERAL]\nSELF_UPDATE_INTERVAL_S=0\n",
        ):
            with self.subTest(data=data[:80]):
                self.assertIs(self.apply_remote(data), self.config)

    def test_remote_settings_are_applied_before_app_constants(self):
        def read_config(config, path):
            config.read_dict(self.config)

        response = MagicMock()
        response.__enter__.return_value.read.return_value = (
            b"[LOCATION]\nLATITUDE=40\nNAME=Remote station\n"
            b"[FEATURES]\nHOURLY_FORECAST=true\n"
        )
        with (
            patch("pathlib.Path.exists", return_value=True),
            patch("configparser.ConfigParser.read", read_config),
            patch("os.makedirs"),
            patch("urllib.request.urlopen", return_value=response),
        ):
            app = runpy.run_path(ws.__file__)
        self.assertEqual(app["LATITUDE"], 40)
        self.assertEqual(app["LOCATION_NAME"], "Remote station")
        self.assertTrue(app["FEATURES"]["HOURLY_FORECAST"])

    def test_remote_settings_accept_a_local_sensor_url(self):
        merged = self.apply_remote(b"[FEATURES]\nLOCAL_SENSOR=http://sensor/readings\n")
        self.assertEqual(merged.get("FEATURES", "LOCAL_SENSOR"), "http://sensor/readings")


class PressureTests(unittest.TestCase):
    def setUp(self):
        self.data = {
            "current": {"time": "2026-12-19T10:30", "temperature_2m": 40, "pressure_msl": 1018.5},
            "hourly": {"time": ["2026-12-19T07:00", "2026-12-19T08:00"],
                       "pressure_msl": [1014.0, 1016.0]},
        }

    def test_open_meteo_pressure_interpolates_three_hour_change(self):
        pressure, trend = ws._open_meteo_pressure(self.data)
        self.assertAlmostEqual(pressure, 1018.5 / 33.86389)
        self.assertAlmostEqual(trend, 3.5 / 33.86389)
        self.data["hourly"]["pressure_msl"][0] = None
        self.assertEqual(ws._open_meteo_pressure(self.data), (pressure, None))
        self.data["current"]["pressure_msl"] = float("nan")
        self.assertEqual(ws._open_meteo_pressure(self.data), (None, None))

    def test_weather_falls_back_when_nws_station_has_no_pressure(self):
        state = ws.AppState()
        with (
            patch.dict(ws.FEATURES, {"LOCAL_SENSOR": False, "ALT_PREDICTIONS": False}),
            patch.object(ws, "_resolve_nws_endpoints", return_value=("forecast", "station", "America/New_York")),
            patch.object(ws, "_cached_fetch", return_value=json.dumps(self.data).encode()) as fetch,
            patch.object(ws, "_fetch_nws_hilo", return_value=({}, None, None, None, None)),
        ):
            state._do_update_weather()
        self.assertEqual(state.pressure_source, "Open-Meteo")
        self.assertAlmostEqual(state.obs_pressure_inhg, 1018.5 / 33.86389)
        self.assertAlmostEqual(state.pressure_trend_3h, 3.5 / 33.86389)
        self.assertIn("past_hours=4", fetch.call_args.args[0])
        self.assertIn("pressure_msl", fetch.call_args.args[0])

    def test_weather_uses_open_meteo_when_nws_endpoint_is_down(self):
        state = ws.AppState()
        with (
            patch.dict(ws.FEATURES, {"LOCAL_SENSOR": False, "ALT_PREDICTIONS": False}),
            patch.object(ws, "_resolve_nws_endpoints", side_effect=RuntimeError("offline")),
            patch.object(ws, "_cached_fetch", return_value=json.dumps(self.data).encode()) as fetch,
            patch.object(ws, "_fetch_nws_hilo") as nws,
        ):
            state._do_update_weather()
        self.assertTrue(state.weather_loaded_once)
        self.assertEqual(state.pressure_source, "Open-Meteo")
        self.assertIn("timezone=auto", fetch.call_args.args[0])
        nws.assert_not_called()

    def test_nws_pressure_takes_priority_without_mixing_trends(self):
        state = ws.AppState()
        with (
            patch.dict(ws.FEATURES, {"LOCAL_SENSOR": False, "ALT_PREDICTIONS": False}),
            patch.object(ws, "_resolve_nws_endpoints", return_value=("forecast", "station", "America/New_York")),
            patch.object(ws, "_cached_fetch", return_value=json.dumps(self.data).encode()),
            patch.object(ws, "_fetch_nws_hilo", return_value=({}, None, None, 30.1, None)),
        ):
            state._do_update_weather()
        self.assertEqual((state.obs_pressure_inhg, state.pressure_trend_3h, state.pressure_source),
                         (30.1, None, "NWS"))

    def test_inline_pressure_fits_after_humidity(self):
        ws.pygame.font.init()
        font_path = os.path.join(os.path.dirname(ws.__file__), "assets", "LiberationSans-Regular.ttf")
        for scale in (0.5, 1, 1.5, 2):
            with self.subTest(scale=scale):
                screen = ws._RenderSurface(
                    ws.pygame.Surface((round(600 * scale), round(100 * scale))), (600, 100)
                )
                font = ws._RenderFont(font_path, 20, scale)
                with patch.object(ws, "draw_text", wraps=ws.draw_text) as text:
                    ws._draw_temperature_readout(screen, font, "NWS", 67, 100, ws.TEXT_BRIGHT, 20, 30.08)
                humidity, pressure = text.call_args_list[-2:]
                self.assertEqual(pressure.args[1], "|  30.08 inHg")
                humidity_image = font.render(humidity.args[1], True, ws.TEXT_BRIGHT)
                pressure_image = font.render(pressure.args[1], True, ws.TEXT_BRIGHT)
                self.assertLessEqual(screen.point((humidity.args[4], 0))[0] + humidity_image.surface.get_width(),
                                     screen.point((pressure.args[4], 0))[0])
                self.assertLessEqual(screen.point((pressure.args[4], 0))[0] + pressure_image.surface.get_width(),
                                     screen.point((550, 0))[0])

    def test_inline_pressure_omits_invalid_readings(self):
        for pressure in (None, float("nan"), float("inf"), -1, 0, True):
            with self.subTest(pressure=pressure), patch.object(ws, "draw_text") as text:
                ws._draw_temperature_readout(MagicMock(), MagicMock(), "NWS", 67, 60, ws.TEXT_BRIGHT, 20, pressure)
            self.assertEqual(len(text.call_args_list), 3)

    def test_pressure_readouts_use_each_sources_own_value(self):
        state = ws.AppState()
        state.sensor_reading = (1000, 68, 54)
        state.weather = {"current": {
            "temperature_2m": 65, "relative_humidity_2m": 72, "weather_code": 0, "pressure_msl": 1018.5,
        }}
        screen = MagicMock()
        screen.get_size.return_value = (1920, 1080)
        fonts = {key: MagicMock() for key in ("medium", "large", "small", "huge", "tiny")}
        fonts["huge"].render.return_value.get_width.return_value = 200
        cases = (
            (True, "NWS", 30.1, 1018.5, [("|  30.10 inHg", ws.TEXT_BRIGHT, 280), ("|  30.08 inHg", ws.GOLD, 306)]),
            (True, "Open-Meteo", 30.08, 1018.5, [("|  30.08 inHg", ws.GOLD, 306)]),
            (True, "NWS", 30.1, None, [("|  30.10 inHg", ws.TEXT_BRIGHT, 280)]),
            (True, None, None, None, []),
            (False, "NWS", 30.1, 1018.5, []),
        )
        for enabled, source, nws, meteo, expected in cases:
            with self.subTest(enabled=enabled, source=source, meteo=meteo):
                state.pressure_source = source
                state.obs_pressure_inhg = nws
                state.weather["current"]["pressure_msl"] = meteo
                with (
                    patch.dict(ws.FEATURES, {"LOCAL_SENSOR": True, "PRESSURE": enabled}),
                    patch.object(ws.time, "time", return_value=1000),
                    patch.object(ws, "draw_text") as text,
                    patch.object(ws, "draw_weather_icon"),
                    patch.object(ws._Draw, "rect"),
                    patch.object(ws, "draw_map", side_effect=RuntimeError("stop")),
                    self.assertRaisesRegex(RuntimeError, "stop"),
                ):
                    ws.draw_screen(screen, state, fonts, 0)
                pressure_calls = [c for c in text.call_args_list if c.args[1].endswith(" inHg")]
                self.assertEqual([(c.args[1], c.args[3], c.args[5]) for c in pressure_calls], expected)
                self.assertTrue(all(c.args[4] == 404 for c in pressure_calls))


class DayNightRenderingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.video_env = patch.dict(os.environ, {"SDL_VIDEODRIVER": "dummy"})
        cls.video_env.start()
        ws.pygame.display.init()
        ws.pygame.display.set_mode((1, 1))
        ws.pygame.font.init()

    @classmethod
    def tearDownClass(cls):
        ws.pygame.display.quit()
        cls.video_env.stop()

    def test_day_night_overlays_use_timezone_aware_utc(self):
        with (
            patch.object(ws.draw_day_night_overlay, "_cache", None, create=True),
            patch.object(ws, "_sun_subpoint_utc", return_value=(0, 0)) as sun,
        ):
            ws.draw_day_night_overlay(ws.pygame.Surface((32, 32)), 128, 128, 2, size=32)
            ws.draw_global_day_night_widget(
                ws.pygame.Surface((520, 266)), ws.AppState(),
                {"tiny": ws.pygame.font.Font(None, 20)}, 0, 0, 520, 266,
            )
        self.assertEqual(sun.call_count, 2)
        for call in sun.call_args_list:
            self.assertIs(call.args[0].tzinfo, ws.timezone.utc)

    def test_global_map_tints_only_the_widget(self):
        state = ws.AppState()
        tile = ws.pygame.Surface((256, 256))
        tile.fill((65, 115, 180))
        data = io.BytesIO()
        ws.pygame.image.save(tile, data, "tile.png")
        state.global_map_tiles = {(x, y): data.getvalue() for x in range(2) for y in range(2)}
        with (
            patch.object(ws, "_sun_subpoint_utc", return_value=(-23.4, 0)),
            patch.object(ws, "LONGITUDE", 0),
            patch.object(ws, "LATITUDE", 0),
        ):
            for scale in (1, 2):
                with self.subTest(scale=scale):
                    surface = ws.pygame.Surface((700 * scale, 300 * scale))
                    surface.fill((7, 9, 11))
                    screen = ws._RenderSurface(surface, (700, 300))
                    font = ws._RenderFont(None, 20, screen.scale)
                    ws.draw_global_day_night_widget(screen, state, {"tiny": font}, 80, 40, 520, 214)
                    for point, tint in (((411, 223), (255, 248, 225, 42)), ((411, 70), (8, 14, 30, 80))):
                        reference = ws.pygame.Surface((1, 1))
                        reference.fill((65, 115, 180))
                        overlay = ws.pygame.Surface((1, 1), ws.pygame.SRCALPHA)
                        overlay.fill(tint)
                        reference.blit(overlay, (0, 0))
                        for actual, expected in zip(surface.get_at(screen.point(point))[:3], reference.get_at((0, 0))[:3]):
                            self.assertLessEqual(abs(actual - expected), 5)
                    self.assertNotEqual(surface.get_at(screen.point((90, 52)))[:3], ws.PANEL)
                    self.assertEqual(surface.get_at(screen.point((30, 30)))[:3], (7, 9, 11))

    def test_global_map_renders_with_cocoa_surface_format(self):
        state = ws.AppState()
        tile = ws.pygame.Surface((256, 256))
        tile.fill((65, 115, 180))
        data = io.BytesIO()
        ws.pygame.image.save(tile, data, "tile.png")
        state.global_map_tiles = {(x, y): data.getvalue() for x in range(2) for y in range(2)}
        real_surface = ws.pygame.Surface
        screen = real_surface((520, 266))
        font = ws.pygame.font.Font(None, 20)

        def cocoa_surface(size, flags=0, *args, **kwargs):
            if flags == 0 and not args and not kwargs:
                return real_surface(size, 0, 32, (0xff0000, 0xff00, 0xff, 0xff000000))
            return real_surface(size, flags, *args, **kwargs)

        with (
            patch.object(ws.pygame, "Surface", side_effect=cocoa_surface),
            patch.object(ws, "_sun_subpoint_utc", return_value=(-23.4, 0)),
            patch.object(ws, "LONGITUDE", 0),
            patch.object(ws, "LATITUDE", 0),
        ):
            ws.draw_global_day_night_widget(screen, state, {"tiny": font}, 0, 0, 520, 266)
        reference = real_surface((1, 1))
        reference.fill((65, 115, 180))
        tint = real_surface((1, 1), ws.pygame.SRCALPHA)
        tint.fill((255, 248, 225, 42))
        reference.blit(tint, (0, 0))
        for actual, expected in zip(screen.get_at((331, 183))[:3], reference.get_at((0, 0))[:3]):
            self.assertLessEqual(abs(actual - expected), 5)

    def test_global_map_centers_on_configured_longitude(self):
        state = ws.AppState()
        for x, color in enumerate(((180, 30, 30), (30, 180, 30))):
            tile = ws.pygame.Surface((256, 256))
            tile.fill(color)
            data = io.BytesIO()
            ws.pygame.image.save(tile, data, "tile.png")
            for y in range(2):
                state.global_map_tiles[(x, y)] = data.getvalue()
        font = ws.pygame.font.Font(None, 20)
        with patch.object(ws, "_sun_subpoint_utc", return_value=(-23.4, 0)):
            for longitude, left_color in ((0, (180, 30, 30)), (180, (30, 180, 30))):
                with self.subTest(longitude=longitude), patch.object(ws, "LONGITUDE", longitude):
                    surface = ws.pygame.Surface((520, 214))
                    ws.draw_global_day_night_widget(surface, state, {"tiny": font}, 0, 0, 520, 214)
                    pixel = surface.get_at((70, 50))
                    self.assertGreater(pixel[left_color.index(180)], pixel[left_color.index(30)])

    def test_global_tiles_are_cached_and_retained_offline(self):
        state = ws.AppState()
        tile = ws.pygame.Surface((256, 256))
        data = io.BytesIO()
        ws.pygame.image.save(tile, data, "tile.png")
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(ws, "TILE_CACHE_DIR", directory),
            patch.dict(ws.FEATURES, {"GLOBAL_DAY_NIGHT": True}),
            patch.object(ws, "safe_fetch", side_effect=lambda url, **kwargs: data.getvalue() if "/tile/1/" in url else None) as fetch,
        ):
            state.update_global_map()
            self.assertEqual(len(state.global_map_tiles), 4)
            self.assertEqual(len(state.global_map_label_tiles), 4)
            self.assertTrue(state._global_map_complete)
            self.assertTrue(state.screen_dirty)
            self.assertEqual(sum("/tile/1/" in c.args[0] for c in fetch.call_args_list), 8)
            fetch.reset_mock()
            cached_state = ws.AppState()
            cached_state.update_global_map()
            self.assertTrue(cached_state._global_map_complete)
            fetch.assert_not_called()
            with patch("builtins.open", side_effect=AssertionError("cache checked again")):
                state.update_global_map()
                cached_state.update_global_map()
            self.assertEqual(len(state.global_map_tiles), 4)
            self.assertEqual(len(state.global_map_label_tiles), 4)
            fetch.reset_mock()
            with patch.dict(ws.FEATURES, {"GLOBAL_DAY_NIGHT": False}):
                state.update_global_map()
            self.assertFalse(any("/tile/1/" in c.args[0] for c in fetch.call_args_list))

    def test_invalid_global_tiles_are_not_cached(self):
        state = ws.AppState()
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(ws, "TILE_CACHE_DIR", directory),
            patch.dict(ws.FEATURES, {"GLOBAL_DAY_NIGHT": True}),
            patch.object(ws, "safe_fetch", return_value=b"not an image"),
        ):
            state.update_global_map()
            self.assertFalse(state.global_map_tiles)
            self.assertFalse(state.global_map_label_tiles)
            self.assertFalse(state._global_map_complete)
            self.assertEqual(list(pathlib.Path(directory).iterdir()), [])

    def test_global_tiles_retry_only_missing_tiles_until_complete(self):
        state = ws.AppState()
        tile = ws.pygame.Surface((256, 256))
        data = io.BytesIO()
        ws.pygame.image.save(tile, data, "tile.png")
        missing = "World_Imagery/MapServer/tile/1/1/1"
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(ws, "TILE_CACHE_DIR", directory),
            patch.dict(ws.FEATURES, {"GLOBAL_DAY_NIGHT": True}),
            patch.object(ws, "safe_fetch", side_effect=lambda url, **kwargs: None if missing in url else data.getvalue()) as fetch,
        ):
            state.update_global_map()
            self.assertFalse(state._global_map_complete)
            self.assertEqual((len(state.global_map_tiles), len(state.global_map_label_tiles)), (3, 4))
            fetch.reset_mock()
            fetch.side_effect = lambda url, **kwargs: data.getvalue()
            state.update_global_map()
            self.assertTrue(state._global_map_complete)
            self.assertEqual(fetch.call_count, 1)
            self.assertIn(missing, fetch.call_args.args[0])

    def test_corrupt_global_tile_is_retried(self):
        state = ws.AppState()
        tile = ws.pygame.Surface((256, 256))
        data = io.BytesIO()
        ws.pygame.image.save(tile, data, "tile.png")
        invalid = b"\x89PNG\r\n\x1a\ntruncated"
        url = "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/1/0/0"
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(ws, "TILE_CACHE_DIR", directory),
            patch.dict(ws.FEATURES, {"GLOBAL_DAY_NIGHT": True}),
            patch.object(ws, "safe_fetch", side_effect=lambda requested, **kwargs: invalid if requested == url else data.getvalue()) as fetch,
        ):
            path = pathlib.Path(directory) / (ws.hashlib.md5(url.encode()).hexdigest() + ".png")
            path.write_bytes(invalid)
            state.update_global_map()
            self.assertFalse(state._global_map_complete)
            self.assertNotIn((0, 0), state.global_map_tiles)
            fetch.reset_mock()
            fetch.side_effect = lambda requested, **kwargs: data.getvalue()
            state.update_global_map()
            self.assertTrue(state._global_map_complete)
            fetch.assert_called_once()
            self.assertEqual(path.read_bytes(), data.getvalue())

    def test_global_tile_cache_read_error_falls_back_to_download(self):
        state = ws.AppState()
        real_open = open
        tile = ws.pygame.Surface((256, 256))
        data = io.BytesIO()
        ws.pygame.image.save(tile, data, "tile.png")

        def open_file(path, mode):
            if mode == "rb":
                raise PermissionError("test cache error")
            return real_open(path, mode)

        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(ws, "TILE_CACHE_DIR", directory),
            patch.dict(ws.FEATURES, {"GLOBAL_DAY_NIGHT": True}),
            patch.object(ws.os.path, "exists", return_value=True),
            patch("builtins.open", side_effect=open_file),
            patch.object(ws, "safe_fetch", return_value=data.getvalue()),
        ):
            state.update_global_map()
            self.assertEqual(len(state.global_map_tiles), 4)

    def test_invalid_global_tile_does_not_prevent_rendering(self):
        state = ws.AppState()
        state.global_map_tiles[(0, 0)] = b"invalid"
        surface = ws.pygame.Surface((520, 214))
        ws.draw_global_day_night_widget(
            surface, state, {"tiny": ws.pygame.font.Font(None, 20)}, 0, 0, 520, 214
        )
        self.assertNotEqual(surface.get_at((100, 100))[:3], (0, 0, 0))

    def test_global_tiles_load_while_main_map_is_blocked(self):
        state = ws.AppState()
        tile = ws.pygame.Surface((256, 256))
        data = io.BytesIO()
        ws.pygame.image.save(tile, data, "tile.png")
        blocked, release = threading.Event(), threading.Event()

        def fetch(url, **kwargs):
            if "/tile/1/" in url:
                return data.getvalue()
            if not blocked.is_set():
                blocked.set()
                release.wait(5)
            return None

        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(ws, "TILE_CACHE_DIR", directory),
            patch.dict(ws.FEATURES, {"GLOBAL_DAY_NIGHT": True}),
            patch.object(ws, "safe_fetch", side_effect=fetch),
        ):
            worker = threading.Thread(target=state.update_map, daemon=True)
            worker.start()
            try:
                self.assertTrue(blocked.wait(5))
                state.screen_dirty = False
                state.update_global_map()
                self.assertTrue(worker.is_alive())
                self.assertEqual(len(state.global_map_tiles), 4)
                self.assertTrue(state.screen_dirty)
            finally:
                release.set()
                worker.join(5)
            self.assertFalse(worker.is_alive())

    def test_global_terminator_connects_at_polar_tangent(self):
        fonts = {"tiny": ws.pygame.font.Font(None, 20)}
        def row(lat):
            return (1 - math.asinh(math.tan(math.radians(lat))) / math.pi) * 256
        top, bottom = round(row(75)), round(row(-71))
        with patch.object(ws, "LONGITUDE", 0), patch.object(ws, "LATITUDE", 0):
            for sun_lat in (-23.4, 23.4):
                surface = ws.pygame.Surface((520, 214))
                with patch.object(ws, "_sun_subpoint_utc", return_value=(sun_lat, 30)):
                    ws.draw_global_day_night_widget(surface, ws.AppState(), fonts, 0, 0, 520, 214)
                tangents = ((math.copysign(90.833 - abs(sun_lat), -sun_lat), 30),
                            (math.copysign(89.167 - abs(sun_lat), sun_lat), -150))
                for lat, lon in tangents:
                    with self.subTest(sun_lat=sun_lat, latitude=lat):
                        tangent_y = 6 + round((row(lat) - top) / (bottom - top) * 202)
                        tangent_x = 6 + round((0.5 + lon / 360) * 508)
                        colors = {surface.get_at((x, y))[:3]
                                  for x in range(tangent_x - 2, tangent_x + 3)
                                  for y in range(tangent_y - 2, tangent_y + 3)}
                        self.assertIn((255, 205, 90), colors)

    def test_sunrise_threshold_matches_on_local_and_global_maps(self):
        local = ws.pygame.Surface((256, 256))
        local.fill((220, 225, 230))
        global_map = ws.pygame.Surface((3600, 214))
        font = ws.pygame.font.Font(None, 20)
        world_w = 128 * 256
        with (
            patch.object(ws.draw_day_night_overlay, "_cache", None, create=True),
            patch.object(ws, "_sun_subpoint_utc", return_value=(0, 0)),
            patch.object(ws, "LONGITUDE", 0),
            patch.object(ws, "LATITUDE", 0),
            patch.object(ws._Draw, "line", wraps=ws._Draw.line) as line,
        ):
            ws.draw_day_night_overlay(local, 89.5 / 360 * world_w, world_w / 2, 128, size=256)
            ws.draw_global_day_night_widget(global_map, ws.AppState(), {"tiny": font}, 0, 0, 3600, 214)
        self.assertGreater(local.get_at((128, 128)).r, 200)
        self.assertLess(local.get_at((68, 128)).r, 180)
        map_w = 3600 - 12
        for lon, is_day in ((-90.4, True), (-91.5, False)):
            column = int((lon + 180) / 360 * map_w) // 3 * 3 + 1
            red = global_map.get_at((6 + column, 100)).r
            if is_day:
                self.assertGreater(red, 200)
            else:
                self.assertLess(red, 180)
        top = round((1 - math.asinh(math.tan(math.radians(75))) / math.pi) * 256)
        bottom = round((1 - math.asinh(math.tan(math.radians(-71))) / math.pi) * 256)
        equator_y = 6 + (256 - top) * 202 / (bottom - top)
        gold_segments = [c.args for c in line.call_args_list if c.args[1] == (255, 205, 90)]
        for lon in (-90.833, 90.833):
            x = 6 + (lon + 180) / 360 * map_w
            self.assertTrue(any(abs(segment[2][0] - x) < 1 and abs(segment[2][1] - equator_y) < 3
                                for segment in gold_segments))

    def test_sunrise_threshold_matches_frederick_example(self):
        lat, lon = math.radians(39.4143), -77.4105
        for minute, is_day in ((25, False), (26, True)):
            sun_lat, sun_lon = ws._sun_subpoint_utc(ws.datetime(2026, 12, 20, 12, minute))
            hour_cos = math.cos(math.radians(lon - sun_lon))
            threshold = ws._sunrise_hour_angle_cos(lat, math.radians(sun_lat))
            self.assertEqual(hour_cos >= threshold, is_day)

    def test_local_shading_uses_mercator_latitude(self):
        n = 2 ** 7
        world_w = n * 256
        colors = []
        with patch.object(ws, "_sun_subpoint_utc", return_value=(-23.4, 0)):
            for latitude in (65, -65):
                world_x = (50 + 180) / 360 * world_w
                world_y = (1 - math.asinh(math.tan(math.radians(latitude))) / math.pi) / 2 * world_w
                surface = ws.pygame.Surface((768, 768))
                surface.fill((220, 225, 230))
                ws.draw_day_night_overlay(surface, world_x, world_y, n)
                colors.append(surface.get_at((384, 384)).r)
        self.assertLess(colors[0], 180)
        self.assertGreater(colors[1], 200)

    def test_local_overlay_recalculates_every_5_seconds(self):
        surface = ws.pygame.Surface((32, 32))
        with (
            patch.object(ws.draw_day_night_overlay, "_cache", None, create=True),
            patch.object(ws.time, "time", side_effect=[30, 34, 35]),
            patch.object(ws, "_sun_subpoint_utc", return_value=(0, 0)) as sun,
        ):
            for expected_calls in (1, 1, 2):
                ws.draw_day_night_overlay(surface, 128, 128, 2, size=32)
                self.assertEqual(sun.call_count, expected_calls)

    def test_local_overlay_slows_down_when_boundary_is_outside_map(self):
        surface = ws.pygame.Surface((32, 32))
        with (
            patch.object(ws.draw_day_night_overlay, "_cache", None, create=True),
            patch.object(ws.time, "time", side_effect=[30, 34, 59, 60, 64, 65, 89, 90]),
            patch.object(ws, "_sun_subpoint_utc", side_effect=[(0, 0), (0, -90), (0, 0), (0, 0)]) as sun,
        ):
            for expected_calls, boundary in ((1, False), (1, False), (1, False), (2, True),
                                             (2, True), (3, False), (3, False), (4, False)):
                ws.draw_day_night_overlay(surface, 256, 256, 2, size=32)
                self.assertEqual(sun.call_count, expected_calls)
                self.assertEqual(ws.draw_day_night_overlay._cache[2], boundary)

    def test_local_overlay_has_a_smooth_boundary(self):
        surface = ws.pygame.Surface((256, 256))
        surface.fill((220, 225, 230))
        with (
            patch.object(ws.draw_day_night_overlay, "_cache", None, create=True),
            patch.object(ws, "_sun_subpoint_utc", return_value=(23.4, 0)),
        ):
            ws.draw_day_night_overlay(surface, 768, 512, 4, size=256)
        colors = {surface.get_at((x, 128))[:3] for x in range(256)}
        self.assertGreater(len(colors), 2)
        self.assertGreater(surface.get_at((0, 128)).r, surface.get_at((255, 128)).r)

    def test_local_shading_wraps_at_the_date_line(self):
        surface = ws.pygame.Surface((256, 256))
        surface.fill((220, 225, 230))
        with (
            patch.object(ws.draw_day_night_overlay, "_cache", None, create=True),
            patch.object(ws, "_sun_subpoint_utc", return_value=(0, 179)),
        ):
            ws.draw_day_night_overlay(surface, 0, 128, 1, size=256)
        self.assertGreater(surface.get_at((128, 128)).r, 200)
        self.assertLess(surface.get_at((0, 128)).r, 180)
        self.assertLess(surface.get_at((255, 128)).r, 180)

    def test_global_widget_fits_below_forecast(self):
        screen = ws.pygame.Surface((1920, 1080))
        fonts = {key: ws.pygame.font.Font(None, 20)
                 for key in ("huge", "large", "medium", "small", "tiny")}
        state = ws.AppState()
        state.motd_last_cycle = ws.time.time()
        for enabled in (False, True):
            with (
                self.subTest(enabled=enabled),
                patch.dict(ws.FEATURES, {
                    "GLOBAL_DAY_NIGHT": enabled, "LOCAL_SENSOR": False,
                    "PRESSURE": False, "SUNTIME": False, "HOURLY_FORECAST": False,
                    "HOURLY_PRECIP": False, "OSV_COUNT": False, "OSV_TIDES": False,
                    "COORDINATE_TIDES": False, "POTOMAC": False,
                }),
                patch.object(ws, "draw_map"),
                patch.object(ws, "draw_wind_widget"),
                patch.object(ws, "draw_global_day_night_widget") as widget,
                patch.object(ws._Draw, "rect", wraps=ws._Draw.rect) as rect,
            ):
                ws.draw_screen(screen, state, fonts, 0)
            rectangles = [call.args[2] for call in rect.call_args_list]
            self.assertIn((1360, 140, 520, 594), rectangles)
            if enabled:
                widget.assert_called_once_with(screen, state, fonts, 1360, 746, w=520, h=266)
                self.assertLessEqual(746 + 266, ws.SCREEN_H - 68)
            else:
                widget.assert_not_called()

    def test_compact_forecast_keeps_descriptions_on_one_line(self):
        font_path = os.path.join(os.path.dirname(ws.__file__), "assets", "LiberationSans-Regular.ttf")
        for scale in (0.5, 1, 2):
            with self.subTest(scale=scale):
                screen = ws._RenderSurface(
                    ws.pygame.Surface((round(1920 * scale), round(1080 * scale))), (1920, 1080)
                )
                fonts = {key: ws._RenderFont(font_path, size, scale) for key, size in (
                    ("huge", 160), ("large", 65), ("medium", 40), ("small", 30),
                    ("tiny", 20), ("sensor", 12), ("table", 22), ("table_compact", 17),
                )}
                state = ws.AppState()
                state.motd_last_cycle = ws.time.time()
                state.weather = {"daily": {
                    "time": [f"2026-12-{day:02}" for day in range(1, 11)],
                    "weather_code": [86] * 10,
                    "temperature_2m_max": [-100] * 10,
                    "temperature_2m_min": [-110] * 10,
                    "precipitation_sum": [0] * 10,
                }}
                with (
                    patch.dict(ws.FEATURES, {key: key == "GLOBAL_DAY_NIGHT" for key in ws.FEATURES}),
                    patch.object(ws, "draw_map"),
                    patch.object(ws, "draw_wind_widget"),
                    patch.object(ws, "draw_global_day_night_widget"),
                    patch.object(ws, "draw_text", wraps=ws.draw_text) as text,
                ):
                    ws.draw_screen(screen, state, fonts, 0)
                lines = [call for call in text.call_args_list if call.args[1] == "Heavy snow showers"]
                highs = [call for call in text.call_args_list if call.args[1] == "-100°"]
                self.assertEqual(len(lines), 10)
                self.assertEqual(len(highs), 10)
                for i, call in enumerate(lines):
                    _, label, font, color, x, y = call.args
                    self.assertIs(font, fonts["table_compact"])
                    image = font.render(label, True, color)
                    logical_rect = image.get_rect(midleft=(x, y))
                    top = screen.point(logical_rect.topleft)[1]
                    row_y = 140 + 34 + i * 56
                    self.assertGreaterEqual(top, screen.point((0, row_y))[1])
                    self.assertLessEqual(top + image.surface.get_height(), screen.point((0, row_y + 56))[1])
                    high = highs[i]
                    high_image = high.args[2].render(high.args[1], True, high.args[3])
                    high_rect = high_image.get_rect(midright=(high.args[4], high.args[5]))
                    right = screen.point(logical_rect.topleft)[0] + image.surface.get_width()
                    self.assertLessEqual(right, screen.point(high_rect.topleft)[0])


class DisplayScalingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        ws.pygame.font.init()
        cls.font_path = os.path.join(os.path.dirname(ws.__file__), "assets", "LiberationSans-Regular.ttf")

    def setUp(self):
        features = patch.dict(ws.FEATURES, {
            "LOCAL_DAY_NIGHT": False, "GLOBAL_DAY_NIGHT": False, "PRESSURE": False,
        })
        features.start()
        self.addCleanup(features.stop)

    def test_dashboard_fits_common_display_sizes_without_stretching(self):
        cases = [
            ((1280, 720), (0, 0, 1280, 720)),
            ((1920, 1080), (0, 0, 1920, 1080)),
            ((1512, 982), (0, 66, 1512, 850)),
            ((3456, 2234), (0, 145, 3456, 1944)),
            ((2560, 1440), (0, 0, 2560, 1440)),
            ((3840, 2160), (0, 0, 3840, 2160)),
            ((3440, 1440), (440, 0, 2560, 1440)),
            ((1280, 1024), (0, 152, 1280, 720)),
            ((1080, 1920), (0, 657, 1080, 607)),
        ]
        for size, bounds in cases:
            with self.subTest(size=size):
                display = ws.pygame.Surface(size)
                display.fill(ws.RED)
                screen = ws._display_surface(display)
                screen.fill(ws.ACCENT)
                ws._Draw.rect(screen, ws.GOLD, (960, 0, 960, 1080))
                viewport = ws.pygame.Rect(bounds)
                for point, color in (
                    (viewport.topleft, ws.ACCENT),
                    ((viewport.left, viewport.bottom - 1), ws.ACCENT),
                    ((viewport.right - 1, viewport.bottom - 1), ws.GOLD),
                ):
                    self.assertEqual(display.get_at(point)[:3], color)
                if viewport.left:
                    self.assertEqual(display.get_at((viewport.left - 1, viewport.centery))[:3], ws.BG)
                    self.assertEqual(display.get_at((viewport.right, viewport.centery))[:3], ws.BG)
                if viewport.top:
                    self.assertEqual(display.get_at((viewport.centerx, viewport.top - 1))[:3], ws.BG)
                    self.assertEqual(display.get_at((viewport.centerx, viewport.bottom))[:3], ws.BG)

    def test_full_hd_keeps_original_pixels_without_resampling(self):
        display = ws.pygame.Surface((1920, 1080))
        screen = ws._display_surface(display)
        with patch.object(ws.pygame.transform, "smoothscale") as scale:
            ws.draw_text(screen, "Forecast", ws._RenderFont(self.font_path, 30, 1), ws.GOLD, 123, 456)
        scale.assert_not_called()

    def test_text_is_rendered_at_native_size_without_bitmap_scaling(self):
        for size in ((1280, 720), (2560, 1440), (3840, 2160)):
            with self.subTest(size=size):
                display = ws.pygame.Surface(size)
                screen = ws._display_surface(display)
                font = ws._RenderFont(self.font_path, 30, screen.scale)
                expected = ws.pygame.font.Font(self.font_path, round(30 * screen.scale)).render(
                    "Forecast 67°", True, ws.GOLD
                )
                with patch.object(ws.pygame.transform, "smoothscale") as scale:
                    image = font.render("Forecast 67°", True, ws.GOLD)
                    ws.draw_text(screen, "Forecast 67°", font, ws.GOLD, 60, 100)
                scale.assert_not_called()
                self.assertEqual(image.surface.get_size(), expected.get_size())
                self.assertEqual(
                    ws.pygame.image.tobytes(image.surface, "RGBA"),
                    ws.pygame.image.tobytes(expected, "RGBA"),
                )
                reference = ws.pygame.Surface(size)
                reference.fill(ws.BG)
                reference.blit(expected, screen.point((60, 100)))
                self.assertEqual(
                    ws.pygame.image.tobytes(display, "RGB"),
                    ws.pygame.image.tobytes(reference, "RGB"),
                )

    def test_chart_lines_use_native_coordinates_and_widths(self):
        display = ws.pygame.Surface((3840, 2160))
        screen = ws._display_surface(display)
        reference = display.copy()
        ws.pygame.draw.line(reference, ws.GOLD, (120, 200), (240, 400), 4)
        ws.pygame.draw.circle(reference, ws.ACCENT, (600, 800), 10, 2)
        with patch.object(ws.pygame.transform, "smoothscale") as scale:
            ws._Draw.line(screen, ws.GOLD, (60, 100), (120, 200), 2)
            ws._Draw.circle(screen, ws.ACCENT, (300, 400), 5, 1)
        scale.assert_not_called()
        self.assertEqual(
            ws.pygame.image.tobytes(display, "RGB"),
            ws.pygame.image.tobytes(reference, "RGB"),
        )

    def test_widget_surfaces_keep_native_text_and_transparency(self):
        display = ws.pygame.Surface((2560, 1440))
        screen = ws._display_surface(display)
        child = screen.child((120, 100))
        font = ws._RenderFont(self.font_path, 20, screen.scale)
        with patch.object(ws.pygame.transform, "smoothscale") as scale:
            ws.draw_text(child, "Wind", font, ws.GOLD, 10, 10)
            screen.blit(child, (60, 100))
        scale.assert_not_called()
        self.assertEqual(child.surface.get_size(), (160, 133))
        self.assertEqual(display.get_at(screen.point((60, 100)))[:3], ws.BG)

    def test_map_and_wind_are_centered_on_macbook_and_hd_displays(self):
        state = ws.AppState()
        state.motd_last_cycle = ws.time.time()
        for size in ((1512, 982), (1920, 1080), (2560, 1440), (3440, 1440)):
            with self.subTest(size=size):
                display = ws.pygame.Surface(size)
                screen = ws._display_surface(display)
                fonts = {
                    key: ws._RenderFont(self.font_path, size, screen.scale)
                    for key, size in (("huge", 160), ("large", 65), ("medium", 40), ("small", 30), ("tiny", 20))
                }
                with patch.object(ws, "draw_map") as draw_map, patch.object(ws, "draw_wind_widget") as wind:
                    ws.draw_screen(screen, state, fonts, 0)
                mx, _, mw, _ = draw_map.call_args.args[3:]
                map_center = mx + mw / 2
                self.assertEqual(map_center, 960)
                self.assertEqual(wind.call_args.args[3], map_center)
                viewport = screen.surface.get_abs_offset()
                self.assertLessEqual(abs(viewport[0] + map_center * screen.scale - size[0] / 2), 1)

    def test_map_marker_and_rounded_mask_use_native_positions(self):
        state = ws.AppState()
        state.map_tiles = {(x, y): b"tile" for x in (-1, 0, 1) for y in (-1, 0, 1)}
        tile = ws.pygame.Surface((256, 256), ws.pygame.SRCALPHA)
        tile.fill(ws.PANEL)
        loaded = MagicMock()
        loaded.convert_alpha.return_value = tile
        for size in ((1512, 982), (1920, 1080), (3456, 2234)):
            with self.subTest(size=size):
                display = ws.pygame.Surface(size)
                screen = ws._display_surface(display)
                fonts = {"tiny": ws._RenderFont(self.font_path, 20, screen.scale)}
                with (
                    patch.object(ws.pygame.image, "load", return_value=loaded),
                    patch.object(ws, "MAP_LAT", ws.LATITUDE),
                    patch.object(ws, "MAP_LONG", ws.LONGITUDE),
                ):
                    ws.draw_map(screen, state, fonts, 550, 160, 820, 720)
                offset_x, offset_y = screen.surface.get_abs_offset()
                for point, color in (((960, 520), ws.TEXT_BRIGHT), ((576, 136), ws.BG)):
                    x, y = screen.point(point)
                    self.assertEqual(display.get_at((x + offset_x, y + offset_y))[:3], color)
                x, y = screen.point((600, 160))
                for actual, expected in zip(display.get_at((x + offset_x, y + offset_y))[:3], ws.PANEL):
                    self.assertLessEqual(abs(actual - expected), 3)

    def test_map_coverage_and_compass_center_match_in_rendered_pixels(self):
        n = 2 ** ws.MAP_ZOOM
        tile = ws.pygame.Surface((256, 256), ws.pygame.SRCALPHA)
        tile.fill(ws.PANEL)
        loaded = MagicMock()
        loaded.convert_alpha.return_value = tile
        for fraction in (0.1, 0.9):
            tile_x, tile_y = 40 + fraction, 50 + fraction
            longitude = tile_x / n * 360 - 180
            latitude = math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * tile_y / n))))
            state = ws.AppState()
            metadata = json.dumps({"host": "https://radar.test", "radar": {"past": [{"path": "/frame"}]}}).encode()
            with (
                patch.object(ws, "MAP_LAT", latitude),
                patch.object(ws, "MAP_LONG", longitude),
                patch.object(ws.os.path, "exists", return_value=False),
                patch.object(ws, "safe_fetch", side_effect=lambda url, **kwargs: metadata if url.endswith("weather-maps.json") else b"\x89PNGtile"),
            ):
                state._do_update_map()
                self.assertEqual(len(state.map_tiles), 16)
                self.assertEqual(set(state.map_tiles), set(state.map_label_tiles))
                self.assertEqual(set(state.map_tiles), set(state.radar_tiles))
                state.map_label_tiles = {}
                state.radar_tiles = {}
                state.weather = {"current": {"temperature_2m": 67, "weather_code": 0, "wind_speed_10m": 18, "wind_direction_10m": 225}}
                state.motd_last_cycle = ws.time.time()
                for size in ((1512, 982), (1728, 1117), (1920, 1080), (3456, 2234)):
                    with self.subTest(fraction=fraction, size=size):
                        display = ws.pygame.Surface(size)
                        screen = ws._display_surface(display)
                        fonts = {
                            key: ws._RenderFont(self.font_path, font_size, screen.scale)
                            for key, font_size in (("huge", 160), ("large", 65), ("medium", 40), ("small", 30), ("tiny", 20))
                        }
                        with patch.object(ws.pygame.image, "load", return_value=loaded):
                            ws.draw_screen(screen, state, fonts, 0)
                        pixels = screen.surface
                        map_y = screen.point((0, 300))[1]
                        map_edges = [x for x in range(round(550 * screen.scale), round(1350 * screen.scale)) if pixels.get_at((x, map_y))[:3] != ws.BG]
                        compass_y = screen.point((0, 886))[1]
                        compass_edges = [x for x in range(round(550 * screen.scale), round(1400 * screen.scale)) if pixels.get_at((x, compass_y))[:3] == ws.TEXT_DIM]
                        expected_width = round(768 * screen.scale)
                        self.assertLessEqual(abs(map_edges[-1] - map_edges[0] + 1 - expected_width), 1)
                        self.assertLessEqual(abs(sum((map_edges[0], map_edges[-1])) / 2 - sum((compass_edges[0], compass_edges[-1])) / 2), 0.5)

    def test_mac_fullscreen_uses_retina_pixels_and_releases_display_mode(self):
        core = MagicMock()
        core.CGDisplayCopyDisplayMode.return_value = 123
        core.CGDisplayModeGetPixelWidth.return_value = 3456
        core.CGDisplayModeGetPixelHeight.return_value = 2234
        with (
            patch.object(ws.sys, "platform", "darwin"),
            patch.object(ws.pygame.display, "get_driver", return_value="cocoa"),
            patch("ctypes.CDLL", return_value=core),
        ):
            self.assertEqual(ws._fullscreen_size(), (3456, 2234))
        core.CGDisplayModeRelease.assert_called_once_with(123)

    def test_non_mac_displays_keep_sdl_resolution_detection(self):
        for platform, driver in (("linux", "x11"), ("win32", "windows"), ("darwin", "dummy")):
            with (
                self.subTest(platform=platform, driver=driver),
                patch.object(ws.sys, "platform", platform),
                patch.object(ws.pygame.display, "get_driver", return_value=driver),
                patch("ctypes.CDLL") as load,
            ):
                self.assertEqual(ws._fullscreen_size(), (0, 0))
                load.assert_not_called()


class ScreenInvalidationTests(unittest.TestCase):
    def test_local_boundary_changes_screen_and_overlay_timing(self):
        now = [120]
        times = iter((125, 150, 151, 155, 160, 161, 165, 180, 185))
        surface = ws.pygame.Surface((32, 32))
        sun_calls = []

        def sun(_):
            sun_calls.append(now[0])
            return (0, -90 if 150 <= now[0] < 160 else 0)

        def draw(_screen, state, _fonts, _tick):
            state.motd_last_cycle = now[0]
            ws.draw_day_night_overlay(surface, 256, 256, 2, size=32)

        with (
            patch.dict(os.environ, {"SDL_VIDEODRIVER": "dummy"}),
            patch.dict(ws.FEATURES, {key: key == "LOCAL_DAY_NIGHT" for key in ws.FEATURES}),
            patch.object(ws.draw_day_night_overlay, "_cache", None, create=True),
            patch.object(ws, "_sun_subpoint_utc", side_effect=sun),
            patch.object(ws, "_fullscreen_size", return_value=(1920, 1080)),
            patch.object(ws.threading, "Thread"),
            patch.object(ws.time, "time", side_effect=lambda: now[0]),
            patch.object(ws.pygame.event, "get", side_effect=[[]] * 9 + [[ws.pygame.event.Event(ws.pygame.QUIT)]]),
            patch.object(ws.pygame.time, "Clock") as clock,
            patch.object(ws, "draw_screen", side_effect=draw),
            self.assertRaises(SystemExit),
        ):
            clock.return_value.tick.side_effect = lambda _: now.__setitem__(0, next(times))
            ws.main()
        self.assertEqual(sun_calls, [120, 150, 155, 160, 180])

    def test_day_night_features_set_redraw_interval(self):
        for feature, boundary in ((None, False), ("LOCAL_DAY_NIGHT", False),
                                  ("LOCAL_DAY_NIGHT", True), ("GLOBAL_DAY_NIGHT", False)):
            now = [120]
            with (
                self.subTest(feature=feature, boundary=boundary),
                patch.dict(os.environ, {"SDL_VIDEODRIVER": "dummy"}),
                patch.dict(ws.FEATURES, {key: key == feature for key in ws.FEATURES}),
                patch.object(ws.draw_day_night_overlay, "_cache", (None, None, boundary, 0), create=True),
                patch.object(ws, "_fullscreen_size", return_value=(1920, 1080)),
                patch.object(ws.threading, "Thread"),
                patch.object(ws.time, "time", side_effect=lambda: now[0]),
                patch.object(ws.pygame.event, "get", side_effect=[
                    [], [], [], [ws.pygame.event.Event(ws.pygame.QUIT)]
                ]),
                patch.object(ws.pygame.time, "Clock") as clock,
                patch.object(ws, "draw_screen"),
                patch.object(ws, "_screen_redraw_due", wraps=ws._screen_redraw_due) as redraw,
                self.assertRaises(SystemExit),
            ):
                clock.return_value.tick.side_effect = lambda _: now.__setitem__(0, now[0] + (5 if now[0] == 120 else 25))
                ws.main()
            keys = [call.args[2] for call in redraw.call_args_list]
            interval = 5 if boundary else 30 if feature else 60
            self.assertEqual(keys, [(interval, t // interval) for t in (120, 125, 150)])

    def test_world_map_worker_starts_only_when_enabled(self):
        for enabled in (False, True):
            with (
                self.subTest(enabled=enabled),
                patch.dict(os.environ, {"SDL_VIDEODRIVER": "dummy"}),
                patch.dict(ws.FEATURES, {key: key == "GLOBAL_DAY_NIGHT" and enabled for key in ws.FEATURES}),
                patch.object(ws, "_fullscreen_size", return_value=(1920, 1080)),
                patch.object(ws.threading, "Thread") as threads,
                patch.object(ws.pygame.event, "get", return_value=[ws.pygame.event.Event(ws.pygame.QUIT)]),
                self.assertRaises(SystemExit),
            ):
                ws.main()
            sources = [c.kwargs["args"][1] for c in threads.call_args_list if c.kwargs.get("args")]
            self.assertEqual("GLOBAL_MAP" in sources, enabled)

    def test_world_map_retries_every_30_seconds_until_complete(self):
        for completion_attempt in (1, 3):
            now = [100]
            times = iter((129, 130, 159, 160, 190, 220))
            attempts = []

            def thread(*, target, daemon, args=()):
                worker = MagicMock()
                if len(args) >= 2 and args[1] == "GLOBAL_MAP":
                    state = args[0]
                    def start():
                        attempts.append(now[0])
                        state._global_map_complete = len(attempts) == completion_attempt
                    worker.start.side_effect = start
                return worker

            with (
                self.subTest(completion_attempt=completion_attempt),
                patch.dict(os.environ, {"SDL_VIDEODRIVER": "dummy"}),
                patch.dict(ws.FEATURES, {key: key == "GLOBAL_DAY_NIGHT" for key in ws.FEATURES}),
                patch.object(ws, "_fullscreen_size", return_value=(1920, 1080)),
                patch.object(ws.threading, "Thread", side_effect=thread),
                patch.object(ws.time, "time", side_effect=lambda: now[0]),
                patch.object(ws.pygame.event, "get", side_effect=[[]] * 6 + [[ws.pygame.event.Event(ws.pygame.QUIT)]]),
                patch.object(ws.pygame.time, "Clock") as clock,
                patch.object(ws, "draw_screen"),
                self.assertRaises(SystemExit),
            ):
                clock.return_value.tick.side_effect = lambda _: now.__setitem__(0, next(times))
                ws.main()
            self.assertEqual(attempts, [100, 130, 160][:completion_attempt])

    def test_redraw_is_skipped_until_state_or_display_time_changes(self):
        state = ws.AppState()
        state.started_at = 0
        state.weather_loaded_once = True
        state.motd_last_cycle = 100
        state.screen_dirty = False
        minute = 120 // 30

        redraw, loading = ws._screen_redraw_due(state, 120, minute, minute, False)
        self.assertFalse(redraw)
        self.assertFalse(loading)

        state.mark_screen_dirty()
        redraw, _ = ws._screen_redraw_due(state, 120, minute, minute, False)
        self.assertTrue(redraw)
        redraw, _ = ws._screen_redraw_due(state, 120, minute, minute, False)
        self.assertFalse(redraw)

        redraw, _ = ws._screen_redraw_due(state, 130, 130 // 30, minute, False)
        self.assertFalse(redraw)
        state.motd_last_cycle = 140
        redraw, _ = ws._screen_redraw_due(state, 150, 150 // 30, minute, False)
        self.assertTrue(redraw)
        state.motd_last_cycle = 100
        redraw, _ = ws._screen_redraw_due(state, 131, minute, minute, False)
        self.assertTrue(redraw)

    def test_update_completion_marks_screen_dirty(self):
        state = ws.AppState()
        state.screen_dirty = False

        ws._run_update_task(state, "TEST", lambda: None)

        self.assertTrue(state.screen_dirty)

    def test_loading_window_start_and_end_trigger_redraws(self):
        state = ws.AppState()
        state.started_at = 100
        state.motd_last_cycle = 180
        state.screen_dirty = False

        redraw, loading = ws._screen_redraw_due(state, 170, "minute", "minute", False)
        self.assertTrue(redraw)
        self.assertTrue(loading)

        redraw, loading = ws._screen_redraw_due(state, 191, "minute", "minute", True)
        self.assertTrue(redraw)
        self.assertFalse(loading)


class ImageLocationConfigTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root = pathlib.Path(__file__).resolve().parent
        spec = importlib.util.spec_from_file_location(
            "configure_location", root / "image" / "configure-location.py"
        )
        cls.location = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.location)

    def test_address_lookup_uses_census_and_returns_latitude_then_longitude(self):
        response = MagicMock()
        response.__enter__.return_value.read.return_value = json.dumps({
            "result": {"addressMatches": [{
                "matchedAddress": "4600 SILVER HILL RD, WASHINGTON, DC, 20233",
                "coordinates": {"x": -76.927, "y": 38.846},
            }]},
        }).encode()
        with patch.object(self.location.urllib.request, "urlopen", return_value=response) as fetch:
            results = self.location.lookup_address("4600 Silver Hill Rd, Washington, DC 20233")
        url = fetch.call_args.args[0]
        self.assertTrue(url.startswith("https://geocoding.geo.census.gov/geocoder/locations/onelineaddress?"))
        params = self.location.urllib.parse.parse_qs(self.location.urllib.parse.urlsplit(url).query)
        self.assertEqual(params["address"], ["4600 Silver Hill Rd, Washington, DC 20233"])
        self.assertEqual(params["benchmark"], ["Public_AR_Current"])
        self.assertEqual(fetch.call_args.kwargs["timeout"], 10)
        self.assertEqual(results, [("4600 SILVER HILL RD, WASHINGTON, DC, 20233", 38.846, -76.927)])

    def test_single_address_match_does_not_confirm_coordinates(self):
        with (
            patch.object(self.location, "dialog", return_value="address") as dialog,
            patch.object(self.location, "lookup_address", return_value=[("Matched", 38.8, -76.9)]) as lookup,
        ):
            result = self.location.choose_location()
        lookup.assert_called_once_with("address")
        self.assertEqual(result, (38.8, -76.9))
        dialog.assert_called_once()

    def test_address_prompt_explains_where_the_address_is_sent(self):
        with (
            patch.object(self.location, "dialog", return_value="address") as dialog,
            patch.object(self.location, "lookup_address", return_value=[("Matched", 39, -77)]),
        ):
            self.assertEqual(self.location.choose_location(), (39, -77))
        prompt = dialog.call_args_list[0].args[1]
        self.assertIn("U.S. Census Bureau", prompt)

    def test_dialog_can_be_cancelled(self):
        result = subprocess.CompletedProcess(["whiptail"], 1, stderr="")
        with patch.object(self.location.subprocess, "run", return_value=result):
            with self.assertRaises(self.location.SetupCancelled):
                self.location.dialog("--inputbox", "Address", "10", "74")

    def test_dialog_error_is_not_reported_as_cancellation(self):
        result = subprocess.CompletedProcess(["whiptail"], 255, stderr="terminal too small")
        with patch.object(self.location.subprocess, "run", return_value=result):
            with self.assertRaisesRegex(OSError, "terminal too small"):
                self.location.dialog("--inputbox", "Address", "10", "74")

    def test_lookup_failure_and_no_match_allow_retry(self):
        for outcome in (OSError("Offline"), []):
            with (
                self.subTest(outcome=outcome),
                patch.object(self.location, "dialog", side_effect=["address", "", "retry"]),
                patch.object(self.location, "lookup_address", side_effect=[outcome, [("Matched", 39, -77)]]),
            ):
                self.assertEqual(self.location.choose_location(), (39, -77))

    def test_confirmed_address_saves_selected_coordinates(self):
        root = pathlib.Path(__file__).resolve().parent
        with tempfile.TemporaryDirectory() as directory:
            settings = pathlib.Path(directory) / "ws-settings.ini"
            settings.write_text((root / "ws-settings.ini.example").read_text())
            with (
                patch.object(sys, "argv", ["configure-location.py", "--interactive", str(settings)]),
                patch.object(self.location, "dialog", side_effect=["Station", "address", "2"]),
                patch.object(self.location, "lookup_address", return_value=[
                    ("First", 1, 2), ("Second", 38.846, -76.927)
                ]),
            ):
                self.location.main()
            config = ConfigParser()
            config.read(settings)
            self.assertEqual(config.get("LOCATION", "NAME"), "Station")
            self.assertEqual(config.getfloat("LOCATION", "LATITUDE"), 38.846)
            self.assertEqual(config.getfloat("LOCATION", "LONGITUDE"), -76.927)

    def test_location_is_saved_and_other_settings_are_kept(self):
        root = pathlib.Path(__file__).resolve().parent
        with tempfile.TemporaryDirectory() as directory:
            settings = pathlib.Path(directory) / "ws-settings.ini"
            settings.write_text((root / "ws-settings.ini.example").read_text())
            subprocess.run(
                [
                    sys.executable,
                    str(root / "image" / "configure-location.py"),
                    str(settings),
                    "Test Station",
                    "39.5",
                    "-77.4",
                ],
                check=True,
            )
            subprocess.run(
                [sys.executable, str(root / "image" / "validate-settings.py"), str(settings)],
                check=True,
            )
            settings.write_text(settings.read_text().replace(
                "LOCAL_SENSOR=\n", "LOCAL_SENSOR=http://10.0.0.47\n"
            ))
            subprocess.run(
                [sys.executable, str(root / "image" / "validate-settings.py"), str(settings)],
                check=True,
            )
            config = ConfigParser()
            config.read(settings)
            self.assertEqual(config.get("LOCATION", "NAME"), "Test Station")
            self.assertEqual(config.getfloat("LOCATION", "LATITUDE"), 39.5)
            self.assertEqual(config.getfloat("LOCATION", "LONGITUDE"), -77.4)
            self.assertFalse(config.getboolean("FEATURES", "SUNTIME"))
            self.assertIn("# Use the nearest NOAA tide prediction station.", settings.read_text())

    def test_invalid_location_does_not_change_settings(self):
        root = pathlib.Path(__file__).resolve().parent
        with tempfile.TemporaryDirectory() as directory:
            settings = pathlib.Path(directory) / "ws-settings.ini"
            settings.write_text((root / "ws-settings.ini.example").read_text())
            original = settings.read_text()
            result = subprocess.run(
                [
                    sys.executable,
                    str(root / "image" / "configure-location.py"),
                    str(settings),
                    "Test Station",
                    "91",
                    "-77.4",
                ],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(settings.read_text(), original)

    def test_setup_preserves_map_and_osv_settings_and_sets_timezone(self):
        root = pathlib.Path(__file__).resolve().parent
        with tempfile.TemporaryDirectory() as directory:
            settings = pathlib.Path(directory) / "ws-settings.ini"
            settings.write_text(
                "[LOCATION]\nNAME=Old\nLATITUDE=39\nLONGITUDE=-77\nMAP_LAT=40\n"
                "[FEATURES]\nSUNTIME=false\nOSV_COUNT=true\nOSV_TIDES=true\n[GENERAL]\nDEPLOYMENT_ID=old\n"
                "SELF_UPDATE_INTERVAL_S=21600\n[OTHER]\nVALUE=keep\n"
            )
            answers = [self.location.SetupCancelled(), "SUNTIME\nALT_PREDICTIONS", "site-1", "3600"]
            with (
                patch.object(self.location, "dialog", side_effect=answers),
                patch.object(self.location, "detect_timezone", return_value="America/New_York") as detect,
                patch.object(self.location, "set_timezone") as set_zone,
            ):
                self.location.interactive_setup(str(settings))
            detect.assert_called_once_with(39, -77)
            set_zone.assert_called_once_with("America/New_York")
            config = ConfigParser()
            config.read(settings)
            self.assertEqual(config.get("LOCATION", "NAME"), "Old")
            self.assertEqual(config.getfloat("LOCATION", "MAP_LAT"), 40)
            self.assertFalse(config.has_option("LOCATION", "MAP_LONG"))
            self.assertTrue(config.getboolean("FEATURES", "OSV_COUNT"))
            self.assertTrue(config.getboolean("FEATURES", "OSV_TIDES"))
            self.assertTrue(config.getboolean("FEATURES", "SUNTIME"))
            self.assertTrue(config.getboolean("FEATURES", "ALT_PREDICTIONS"))
            self.assertFalse(config.getboolean("FEATURES", "POTOMAC"))
            self.assertEqual(config.get("GENERAL", "DEPLOYMENT_ID"), "site-1")
            self.assertEqual(config.getint("GENERAL", "SELF_UPDATE_INTERVAL_S"), 3600)
            self.assertEqual(config.get("OTHER", "VALUE"), "keep")

    def test_cancelled_setup_does_not_save_location(self):
        with tempfile.TemporaryDirectory() as directory:
            settings = pathlib.Path(directory) / "ws-settings.ini"
            original = "[LOCATION]\n[FEATURES]\n[GENERAL]\n"
            settings.write_text(original)
            with (
                patch.object(self.location, "interactive_location", return_value=("New", 39, -77)),
                patch.object(self.location, "dialog", side_effect=self.location.SetupCancelled),
                self.assertRaises(self.location.SetupCancelled),
            ):
                self.location.interactive_setup(str(settings))
            self.assertEqual(settings.read_text(), original)

    def test_timezone_failure_does_not_save_settings(self):
        with tempfile.TemporaryDirectory() as directory:
            settings = pathlib.Path(directory) / "ws-settings.ini"
            original = "[LOCATION]\nNAME=Old\nLATITUDE=39\nLONGITUDE=-77\n"
            settings.write_text(original)
            with (
                patch.object(self.location, "dialog", side_effect=[
                    self.location.SetupCancelled(), "", "", "21600",
                ]),
                patch.object(self.location, "detect_timezone", side_effect=OSError("Offline")),
                self.assertRaisesRegex(OSError, "Time zone setup failed"),
            ):
                self.location.interactive_setup(str(settings))
            self.assertEqual(settings.read_text(), original)

    def test_timezone_lookup_and_passwordless_command(self):
        response = MagicMock()
        response.__enter__.return_value.read.return_value = b'{"properties":{"timeZone":"America/New_York"}}'
        with patch.object(self.location.urllib.request, "urlopen", return_value=response):
            timezone = self.location.detect_timezone(39.1, -77.2)
        with patch.object(self.location.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run:
            self.location.set_timezone(timezone)
        self.assertEqual(run.call_args.args[0], ["timedatectl", "--no-ask-password", "set-timezone", "America/New_York"])

    def test_new_location_sets_its_timezone(self):
        with tempfile.TemporaryDirectory() as directory:
            settings = pathlib.Path(directory) / "ws-settings.ini"
            settings.write_text("[LOCATION]\n[FEATURES]\n[GENERAL]\n")
            with (
                patch.object(self.location, "interactive_location", return_value=("New", 47.6, -122.3)),
                patch.object(self.location, "dialog", side_effect=["", "", "21600"]),
                patch.object(self.location, "detect_timezone", return_value="America/Los_Angeles") as detect,
                patch.object(self.location, "set_timezone") as set_zone,
            ):
                self.location.interactive_setup(str(settings))
            detect.assert_called_once_with(47.6, -122.3)
            set_zone.assert_called_once_with("America/Los_Angeles")
            config = ConfigParser()
            config.read(settings)
            self.assertEqual(config.getfloat("LOCATION", "LONGITUDE"), -122.3)

class ImageBuilderTests(unittest.TestCase):
    def test_settings_are_optional_and_explicit_overrides_are_validated(self):
        root = pathlib.Path(__file__).resolve().parent
        with tempfile.TemporaryDirectory() as directory:
            base = pathlib.Path(directory)
            project = base / "project"
            project.mkdir()
            for name in ("build-image-simpler.sh", "ws-settings.ini.example"):
                shutil.copy(root / name, project / name)
            shutil.copytree(root / "image", project / "image")
            (project / "image" / "check-image.py").write_text("pass\n")
            commands = base / "commands"
            commands.mkdir()
            for name, body in {
                "docker": 'if [ "$1" = info ]; then case "$*" in *OSType*) echo linux ;; *) echo "[]" ;; esac; fi',
                "curl": 'for arg in "$@"; do output="$arg"; done\n: > "$output"',
                "git": 'if [ "$1" = clone ]; then for arg in "$@"; do dest="$arg"; done\n'
                       'mkdir -p "$dest"; : > "$dest/weather_station.py"; else echo revision; fi',
            }.items():
                command = commands / name
                command.write_text(f"#!/bin/sh\n{body}\n")
                command.chmod(0o755)
            home = base / "home"
            home.mkdir()
            env = dict(os.environ, HOME=str(home), PATH=f"{commands}:{os.environ['PATH']}")
            env.pop("WS_IMAGE_SETTINGS", None)
            env.pop("WS_IMAGE_WALLPAPER", None)
            env.pop("WS_IMAGE_REPOSITORY", None)
            env.pop("WS_IMAGE_REF", None)
            example = (project / "ws-settings.ini.example").read_text()

            def build():
                return subprocess.run(
                    ["bash", str(project / "build-image-simpler.sh")],
                    env=env, text=True, capture_output=True, timeout=30,
                )

            for home_settings in (None, "invalid settings"):
                if home_settings:
                    (home / "ws-settings.ini").write_text(home_settings)
                result = build()
                self.assertEqual(result.returncode, 0, result.stderr)
                staged = sorted((project / ".image-build").glob("base-*/files/ws-settings.ini"))
                self.assertTrue(staged)
                self.assertTrue(all(path.read_text() == example for path in staged))

            override = base / "override.ini"
            override.write_text("[LOCATION]\nNAME=Test\nLATITUDE=39\nLONGITUDE=-77\n")
            env["WS_IMAGE_SETTINGS"] = str(override)
            result = build()
            self.assertEqual(result.returncode, 0, result.stderr)
            staged = list((project / ".image-build").glob("base-*/files/ws-settings.ini"))
            self.assertEqual(sum(path.read_text() == override.read_text() for path in staged), 1)

            override.write_text("invalid settings")
            result = build()
            self.assertNotEqual(result.returncode, 0)


class ImageSetupTests(unittest.TestCase):
    def test_first_boot_session_focuses_setup_before_starting_desktop(self):
        root = pathlib.Path(__file__).resolve().parent
        with tempfile.TemporaryDirectory() as directory:
            home = pathlib.Path(directory)
            commands = {
                "xset": "exit 0",
                "openbox": "exit 0",
                "lxpolkit": "exit 0",
                "xterm": 'while [ ! -f "$HOME/focused" ]; do sleep 0.05; done\n'
                         'touch "$HOME/.weather-station-setup-complete"',
                "xdotool": 'case "$1" in search) echo 123 ;; '
                           'windowfocus) touch "$HOME/focused" ;; esac',
                "pcmanfm": 'test -f "$HOME/focused" && touch "$HOME/desktop-started"',
                "timeout": 'shift\nexec "$@"',
            }
            for name, body in commands.items():
                command = home / name
                command.write_text(f"#!/bin/sh\n{body}\n")
                command.chmod(0o755)
            session = (root / "image" / "weather-station-session").read_text().replace(
                "/usr/local/bin/weather-station-launch", "true"
            )
            script = home / "session"
            script.write_text(session)
            env = dict(os.environ, HOME=directory, PATH=f"{directory}:{os.environ['PATH']}")
            result = subprocess.run(
                ["bash", str(script)], env=env, text=True, capture_output=True, timeout=10,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue((home / "focused").exists())
            self.assertTrue((home / "desktop-started").exists())

    def test_completed_first_boot_does_not_run_again(self):
        root = pathlib.Path(__file__).resolve().parent
        setup = root / "image" / "weather-station-first-boot"
        with tempfile.TemporaryDirectory() as directory:
            home = pathlib.Path(directory)
            (home / ".weather-station-setup-complete").touch()
            completed = subprocess.run(
                ["bash", str(setup)], env=dict(os.environ, HOME=directory),
                input="", text=True, capture_output=True,
            )
            self.assertEqual(completed.returncode, 0)
            self.assertEqual(completed.stdout, "")
            self.assertTrue((home / ".weather-station-setup-complete").exists())

    def test_setup_requires_connected_wifi_and_opens_all_settings(self):
        root = pathlib.Path(__file__).resolve().parent
        with tempfile.TemporaryDirectory() as directory:
            home = pathlib.Path(directory)
            settings = home / "ws-settings.ini"
            original = "[LOCATION]\nNAME=Station\nLATITUDE=39\nLONGITUDE=-77\n[FEATURES]\nSUNTIME=false\n"
            settings.write_text(original)
            nmcli = home / "nmcli"
            whiptail = home / "whiptail"
            whiptail.write_text(
                '#!/bin/sh\ncase "$*" in *--yesno*) exit 1 ;; '
                '*"Self-update interval"*) echo 3600 >&2 ;; '
                '*--checklist*) echo SUNTIME >&2 ;; esac\nexit 0\n'
            )
            whiptail.chmod(0o755)
            (home / "configure-location.py").write_text(
                (root / "image" / "configure-location.py").read_text().replace(
                    "timezone = detect_timezone(lat, lon)", 'timezone = "America/New_York"'
                )
            )
            timedatectl = home / "timedatectl"
            timedatectl.write_text('#!/bin/sh\nprintf "%s\\n" "$*" > "$HOME/timezone-command"\n')
            timedatectl.chmod(0o755)
            setup = home / "weather-station-setup"
            setup.write_text((root / "image" / "weather-station-setup").read_text().replace(
                "SHARE=/usr/local/share/weather-station", f'SHARE="{home}"'
            ))
            env = dict(os.environ, HOME=directory, PATH=f"{directory}:{os.environ['PATH']}")
            nmcli.write_text("#!/bin/sh\nprintf 'ethernet:connected\\nwifi:disconnected\\n'\n")
            nmcli.chmod(0o755)
            result = subprocess.run(
                ["bash", str(setup)], env=env, input="", text=True, capture_output=True
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Connect to Wi-Fi", result.stderr)
            self.assertEqual(settings.read_text(), original)
            nmcli.write_text("#!/bin/sh\nexit 1\n")
            result = subprocess.run(
                ["bash", str(setup)], env=env, input="", text=True, capture_output=True
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Cannot check Wi-Fi", result.stderr)
            self.assertEqual(settings.read_text(), original)
            nmcli.write_text("#!/bin/sh\nprintf 'wifi:connected\\n'\n")
            result = subprocess.run(
                ["bash", str(setup)], env=env, input="n\n\n\n", text=True, capture_output=True
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            config = ConfigParser()
            config.read(settings)
            self.assertTrue(config.getboolean("FEATURES", "SUNTIME"))
            self.assertEqual(config.getint("GENERAL", "SELF_UPDATE_INTERVAL_S"), 3600)
            self.assertEqual((home / "timezone-command").read_text().strip(),
                             "--no-ask-password set-timezone America/New_York")


class CurrentTemperatureTests(unittest.TestCase):
    def test_air_quality_categories_and_missing_reading(self):
        screen = MagicMock()
        font = MagicMock()
        font.render.return_value.get_width.return_value = 140
        cases = (
            (0, (0, 228, 0), "Good"),
            (50, (0, 228, 0), "Good"),
            (51, (255, 255, 0), "Moderate"),
            (100, (255, 255, 0), "Moderate"),
            (101, (255, 126, 0), "Unhealthy for Sensitive Groups"),
            (150, (255, 126, 0), "Unhealthy for Sensitive Groups"),
            (151, (255, 0, 0), "Unhealthy"),
            (200, (255, 0, 0), "Unhealthy"),
            (201, (143, 63, 151), "Very Unhealthy"),
            (300, (143, 63, 151), "Very Unhealthy"),
            (301, (126, 0, 35), "Hazardous"),
        )
        for value, color, category in cases:
            with self.subTest(aqi=value), patch.object(ws, "draw_text") as text, \
                    patch.object(ws._Draw, "rect") as rect:
                ws.draw_air_quality(screen, font, value)
                text.assert_any_call(screen, f"Air Quality: {value}", font, ws.TEXT_BRIGHT, 60, 338)
                text.assert_any_call(screen, f"({category})", font, ws.TEXT_BRIGHT, 230, 338)
                rect.assert_called_once_with(screen, color, (208, 342, 14, 14))
        with patch.object(ws, "draw_text") as text, patch.object(ws._Draw, "rect") as rect:
            ws.draw_air_quality(screen, font, None)
            text.assert_any_call(screen, "Air Quality: --", font, ws.TEXT_BRIGHT, 60, 338)
            rect.assert_not_called()

    def test_air_quality_failure_and_recovery_do_not_replace_weather(self):
        state = ws.AppState()
        state.weather = {"current": {"temperature_2m": 65}}
        with patch.object(ws, "_cached_fetch", side_effect=[
            b'{"current":{"us_aqi":66}}', None, b'{"current":{"us_aqi":45}}',
        ]) as fetch:
            state.update_air_quality()
            self.assertEqual(state.air_quality, 66)
            self.assertIn("current=us_aqi", fetch.call_args.args[0])
            state.update_air_quality()
            self.assertIsNone(state.air_quality)
            state.update_air_quality()
            self.assertEqual(state.air_quality, 45)
        self.assertEqual(state.weather["current"]["temperature_2m"], 65)

    def test_air_quality_indicator_follows_the_value(self):
        ws.pygame.font.init()
        font_path = os.path.join(os.path.dirname(ws.__file__), "assets", "LiberationSans-Regular.ttf")
        for scale in (1, 2):
            font = ws._RenderFont(font_path, 20, scale)
            for value in (9, 100, 301):
                with self.subTest(scale=scale, value=value), \
                        patch.object(ws, "draw_text") as text, patch.object(ws._Draw, "rect") as rect:
                    ws.draw_air_quality(MagicMock(), font, value)
                expected_x = 60 + font.render(f"Air Quality: {value}", True, ws.TEXT_BRIGHT).get_width() + 8
                self.assertEqual(rect.call_args.args[2], (expected_x, 342, 14, 14))
                self.assertEqual(text.call_args.args[4:6], (expected_x + 22, 338))

    def test_air_quality_has_space_above_and_below(self):
        ws.pygame.font.init()
        font_path = os.path.join(os.path.dirname(ws.__file__), "assets", "LiberationSans-Regular.ttf")
        state = ws.AppState()
        state.weather = {"daily": {"sunrise": ["2026-12-20T07:25"], "sunset": ["2026-12-20T16:48"]}}
        for scale in (0.5, 1, 1.5, 2):
            with self.subTest(scale=scale):
                screen = ws._RenderSurface(
                    ws.pygame.Surface((round(520 * scale), round(500 * scale))), (520, 500)
                )
                fonts = {"tiny": ws._RenderFont(font_path, 20, scale),
                         "small": ws._RenderFont(font_path, 30, scale)}
                with patch.object(ws, "draw_text", wraps=ws.draw_text) as text:
                    ws._draw_temperature_readout(screen, fonts["tiny"], "Open-Meteo", 65, 72, ws.GOLD, 306)
                    ws.draw_air_quality(screen, fonts["tiny"], 66)
                    ws.draw_suntime(screen, state, fonts, 60, ws._COL_Y_TOP)
                bounds = {}
                for call in text.call_args_list:
                    _, label, font, color, x, y = call.args
                    if label in ("Open-Meteo", "Air Quality: 66", "Sun up"):
                        image = font.render(label, True, color)
                        top = screen.point((x, y))[1]
                        bounds[label] = (top, top + image.surface.get_height())
                gap = round(4 * scale)
                self.assertGreaterEqual(bounds["Air Quality: 66"][0] - bounds["Open-Meteo"][1], gap)
                self.assertGreaterEqual(bounds["Sun up"][0] - bounds["Air Quality: 66"][1], gap)

    def test_air_quality_shows_when_weather_is_unavailable(self):
        state = ws.AppState()
        state.air_quality = 66
        screen = MagicMock()
        screen.get_size.return_value = (1920, 1080)
        fonts = {key: MagicMock() for key in ("medium", "large", "small", "huge", "tiny")}
        fonts["tiny"].render.return_value.get_width.return_value = 180
        with (
            patch.dict(ws.FEATURES, {"LOCAL_SENSOR": False}),
            patch.object(ws, "draw_text") as text,
            patch.object(ws._Draw, "rect"),
            patch.object(ws, "draw_map", side_effect=RuntimeError("stop")),
            self.assertRaisesRegex(RuntimeError, "stop"),
        ):
            ws.draw_screen(screen, state, fonts, 0)
        labels = [call.args[1] for call in text.call_args_list]
        self.assertIn("Air Quality: 66", labels)
        self.assertIn("(Moderate)", labels)

    def test_top_left_shows_both_sources_and_missing_humidity(self):
        class StopDrawing(Exception):
            pass

        state = ws.AppState()
        state.sensor_reading = (1000, 68, 54)
        state.air_quality = 66
        state.obs_temp_f = 67.4
        state.obs_rh = 60.6
        state.weather = {"current": {
            "temperature_2m": 65.2, "relative_humidity_2m": 72, "weather_code": 0,
        }}
        screen = MagicMock()
        screen.get_size.return_value = (1920, 1080)
        fonts = {key: MagicMock() for key in ("medium", "large", "small", "huge", "tiny")}
        fonts["huge"].render.return_value.get_width.return_value = 200
        fonts["tiny"].render.return_value.get_width.return_value = 180
        with (
            patch.dict(ws.FEATURES, {"LOCAL_SENSOR": True}),
            patch.object(ws.time, "time", return_value=1000),
            patch.object(ws, "draw_text") as text,
            patch.object(ws, "draw_weather_icon"),
            patch.object(ws._Draw, "rect"),
            patch.object(ws, "draw_map", side_effect=StopDrawing),
        ):
            with self.assertRaises(StopDrawing):
                ws.draw_screen(screen, state, fonts, 0)
            self.assertEqual(fonts["huge"].render.call_args.args[0], "65°")
            labels = [c.args[1] for c in text.call_args_list]
            for source, temp, humidity, color, y in (
                ("Live", "68°", "54%", ws.ACCENT, 254),
                ("NWS", "67°", "61%", ws.TEXT_BRIGHT, 280),
                ("Open-Meteo", "65°", "72%", ws.GOLD, 306),
            ):
                text.assert_any_call(screen, source, fonts["tiny"], color, 60, y)
                text.assert_any_call(screen, temp, fonts["tiny"], color, 235, y, anchor="topright")
                text.assert_any_call(screen, f"|  Humidity {humidity}", fonts["tiny"], color, 246, y)
            self.assertIn("Air Quality: 66", labels)
            self.assertIn("(Moderate)", labels)
            meteo = next(c for c in text.call_args_list if c.args[1] == "Open-Meteo")
            aqi = next(c for c in text.call_args_list if c.args[1] == "Air Quality: 66")
            self.assertGreater(aqi.args[5], meteo.args[5])
            state.weather["current"]["relative_humidity_2m"] = None
            state.obs_temp_f = None
            state.obs_rh = float("nan")
            text.reset_mock()
            with self.assertRaises(StopDrawing):
                ws.draw_screen(screen, state, fonts, 0)
            text.assert_any_call(screen, "|  Humidity --%", fonts["tiny"], ws.GOLD, 246, 306)
            text.assert_any_call(screen, "--°", fonts["tiny"], ws.TEXT_BRIGHT, 235, 280, anchor="topright")
            text.assert_any_call(screen, "|  Humidity --%", fonts["tiny"], ws.TEXT_BRIGHT, 246, 280)

    def test_display_uses_open_meteo_temperature(self):
        class StopDrawing(Exception):
            pass

        state = ws.AppState()
        state.weather = {"current": {"temperature_2m": 66.8, "weather_code": 0}}
        state.obs_temp_f = 37.4
        screen = MagicMock()
        screen.get_size.return_value = (1920, 1080)
        fonts = {key: MagicMock() for key in ("medium", "large", "small", "huge", "tiny")}
        fonts["huge"].render.return_value.get_height.return_value = 160
        with (
            patch.object(ws, "draw_text") as text,
            patch.object(ws, "draw_weather_icon") as icon,
            patch.object(ws, "draw_map", side_effect=StopDrawing),
            self.assertRaises(StopDrawing),
        ):
            ws.draw_screen(screen, state, fonts, 0)
        self.assertEqual(fonts["huge"].render.call_args.args[0], "67°")
        screen.blit.assert_called_once_with(fonts["huge"].render.return_value, (60, 100))
        clock = text.call_args_list[0]
        date = text.call_args_list[2]
        self.assertEqual(clock.args[3], ws.TEXT_BRIGHT)
        self.assertEqual(date.args[3], ws.TEXT_BRIGHT)
        self.assertEqual(clock.args[4:], (1880, 40))
        self.assertEqual(clock.kwargs, {"anchor": "topright"})
        self.assertEqual(icon.call_args.args[3], 180)

    def test_large_temperature_uses_open_meteo_with_or_without_sensor(self):
        state = ws.AppState()
        state.obs_temp_f = 90
        screen = MagicMock()
        screen.get_size.return_value = (1920, 1080)
        fonts = {key: MagicMock() for key in ("medium", "large", "small", "huge", "tiny")}
        cases = (
            (True, (1000, 68, 54), {"temperature_2m": 65.2, "weather_code": 0}, "65°"),
            (True, (0, 68, 54), {"temperature_2m": 65.2, "weather_code": 0}, "65°"),
            (False, None, {"temperature_2m": 65.2}, "65°"),
            (True, (1000, 68, 54), {"temperature_2m": None, "weather_code": 0}, "--°"),
            (True, (1000, 68, 54), {"temperature_2m": float("nan"), "weather_code": 0}, "--°"),
            (True, (1000, 68, 54), None, "--°"),
        )
        for enabled, sensor, current, expected in cases:
            with self.subTest(enabled=enabled, current=current, sensor=sensor):
                state.sensor_reading = sensor
                state.weather = {"current": current} if current else None
                fonts["huge"].render.reset_mock()
                with (
                    patch.dict(ws.FEATURES, {"LOCAL_SENSOR": enabled}),
                    patch.object(ws.time, "time", return_value=1000),
                    patch.object(ws, "draw_text"),
                    patch.object(ws, "draw_weather_icon"),
                    patch.object(ws._Draw, "rect"),
                    patch.object(ws, "draw_map", side_effect=RuntimeError("stop")),
                    self.assertRaisesRegex(RuntimeError, "stop"),
                ):
                    ws.draw_screen(screen, state, fonts, 0)
                self.assertEqual(fonts["huge"].render.call_args.args[0], expected)

    def test_left_widgets_use_the_space_below_the_raised_temperature(self):
        state = ws.AppState()
        state.motd_last_cycle = ws.time.time()
        screen = MagicMock()
        screen.get_size.return_value = (1920, 1080)
        fonts = {key: MagicMock() for key in ("medium", "large", "small", "huge", "tiny")}
        fonts["small"].render.return_value.get_width.return_value = 100
        with (
            patch.dict(ws.FEATURES, {key: key in ("SUNTIME", "HOURLY_FORECAST") for key in ws.FEATURES}),
            patch.object(ws, "draw_text"),
            patch.object(ws, "draw_map"),
            patch.object(ws, "draw_wind_widget"),
            patch.object(ws._Draw, "rect"),
            patch.object(ws._Draw, "line"),
            patch.object(ws, "draw_suntime") as suntime,
            patch.object(ws, "draw_hourly_widget") as hourly,
        ):
            ws.draw_screen(screen, state, fonts, 0)
        self.assertEqual(suntime.call_args.args[4], 366)
        self.assertEqual(hourly.call_args.args[4], 458)

    def test_update_keeps_nws_highs_and_lows(self):
        state = ws.AppState()
        hilo = {"2026-10-22": (70, 45)}
        with (
            patch.object(ws, "_resolve_nws_endpoints", return_value=("forecast", "station", "America/New_York")),
            patch.object(ws, "_cached_fetch", return_value=b'{"current": {"temperature_2m": 67}}'),
            patch.object(ws, "_fetch_nws_hilo", return_value=(hilo, None, None, None, None)),
            patch.dict(ws.FEATURES, {"ALT_PREDICTIONS": False}),
        ):
            state._do_update_weather()
        self.assertEqual(state.nws_hilo, hilo)
        self.assertEqual(state.weather["current"]["temperature_2m"], 67)


class ForecastTableTests(unittest.TestCase):
    def test_sensor_is_drawn_below_right_forecast(self):
        state = ws.AppState()
        state.motd_last_cycle = ws.time.time()
        screen = MagicMock()
        screen.get_size.return_value = (1920, 1080)
        fonts = {key: MagicMock() for key in ("tiny", "small", "medium", "large", "huge", "table")}
        fonts["huge"].render.return_value.get_width.return_value = 200
        fonts["small"].render.return_value.get_width.return_value = 100
        with (
            patch.dict(ws.FEATURES, {key: key == "LOCAL_SENSOR" for key in ws.FEATURES}),
            patch.object(ws, "draw_map"),
            patch.object(ws, "draw_wind_widget"),
            patch.object(ws, "draw_text"),
            patch.object(ws._Draw, "rect"),
            patch.object(ws._Draw, "line"),
            patch.object(ws, "draw_sensor_widget") as sensor,
        ):
            ws.draw_screen(screen, state, fonts, 0)
        sensor.assert_called_once()
        self.assertEqual(sensor.call_args.args[3:], (1360, 798))
        self.assertEqual(sensor.call_args.kwargs, {"w": 520, "h": 202})

    def test_table_keeps_daily_values_and_missing_forecast_rows(self):
        state = ws.AppState()
        state.motd_last_cycle = ws.time.time()
        daily = {
            "time": [f"2026-12-{day:02}" for day in range(4, 14)],
            "weather_code": [0] * 10,
            "temperature_2m_max": [70] * 10,
            "temperature_2m_min": [40] * 10,
            "precipitation_sum": [25.4] + [0] * 9,
        }
        state.nws_hilo = {daily["time"][0]: (90, 10), daily["time"][1]: (75, 35)}
        screen = MagicMock()
        screen.get_size.return_value = (1920, 1080)
        fonts = {key: MagicMock() for key in ("tiny", "small", "medium", "large", "huge", "table")}
        fonts["small"].render.return_value.get_width.return_value = 100
        for available in (True, False):
            state.weather = {"daily": daily} if available else None
            with (
                self.subTest(available=available),
                patch.dict(ws.FEATURES, {key: False for key in ws.FEATURES}),
                patch.object(ws, "draw_map"),
                patch.object(ws, "draw_wind_widget"),
                patch.object(ws, "draw_weather_icon"),
                patch.object(ws, "draw_text") as text,
                patch.object(ws._Draw, "rect"),
                patch.object(ws._Draw, "line"),
            ):
                ws.draw_screen(screen, state, fonts, 0)
            cells = [c for c in text.call_args_list if c.args[2] is fonts["table"]]
            labels = [c.args[1] for c in cells]
            self.assertEqual(len(cells), 5 + 10 * 5)
            if available:
                self.assertIn("70°", labels)
                self.assertIn("75°", labels)
                self.assertIn('1.00"', labels)
                self.assertEqual(labels.count("Dry"), 9)
                self.assertTrue(any(c.args[1] == "Dec 13" for c in text.call_args_list))
            else:
                self.assertEqual(labels.count("No forecast"), 10)
                self.assertEqual(labels.count("--"), 20)

    def test_temperature_widget_uses_white_for_open_meteo(self):
        ws.pygame.font.init()
        font = ws.pygame.font.Font(None, 20)
        times = [f"2026-12-04T{hour:02}:00" for hour in range(8, 11)]
        for show_alt in (False, True):
            with (
                self.subTest(show_alt=show_alt),
                patch.dict(ws.FEATURES, {"ALT_PREDICTIONS": show_alt}),
                patch.object(ws, "_hourly_series", side_effect=[
                    (times, [60, 65, 70]), (times, [61, 66, 71]),
                ]),
                patch.object(ws, "draw_text") as text,
                patch.object(ws._Draw, "rect"),
                patch.object(ws._Draw, "line") as line,
                patch.object(ws._Draw, "lines") as lines,
                patch.object(ws._Draw, "circle") as circle,
            ):
                ws.draw_hourly_widget(
                    MagicMock(), ws.AppState(), {"tiny": font, "small": font}, 80, 310
                )
            self.assertEqual([c.args[1] for c in lines.call_args_list],
                             [ws.TEXT_BRIGHT, ws.GOLD] if show_alt else [ws.TEXT_BRIGHT])
            self.assertEqual([c.args[1] for c in circle.call_args_list].count(ws.TEXT_BRIGHT), 3)
            for value in (60, 65, 70):
                label = next(c for c in text.call_args_list if c.args[1] == f"{value}°")
                self.assertEqual(label.args[3], ws.TEXT_BRIGHT)
            if show_alt:
                self.assertEqual([c.args[1] for c in circle.call_args_list].count(ws.GOLD), 3)
                self.assertTrue(any(c.args[1] == ws.TEXT_BRIGHT and c.args[-1] == 3 for c in line.call_args_list))
                for value in (61, 66, 71):
                    label = next(c for c in text.call_args_list if c.args[1] == f"{value}°")
                    self.assertEqual(label.args[3], ws.GOLD)

    def test_temperature_labels_and_legend_do_not_overlap(self):
        ws.pygame.font.init()
        font_path = os.path.join(os.path.dirname(ws.__file__), "assets", "LiberationSans-Regular.ttf")
        times = [f"2026-12-04T{hour:02}:00" for hour in range(8, 16)]
        forecasts = (
            ([60] * 8, [60] * 8),
            ([-100, -90, -70, -30, 0, 40, 80, 100], [-99, -91, -68, -32, 1, 38, 82, 99]),
            ([30, 35, 40, 45, 50, 55, 60, 65], [65, 60, 55, 50, 45, 40, 35, 30]),
        )
        for scale in (0.5, 1, 1.5, 2):
            screen = ws._RenderSurface(
                ws.pygame.Surface((round(600 * scale), round(500 * scale))), (600, 500)
            )
            fonts = {"tiny": ws._RenderFont(font_path, 20, scale),
                     "chart_label": ws._RenderFont(font_path, 18, scale)}
            for height in (150, 200, 400):
                for om, nws in forecasts:
                    for show_alt in (False, True):
                        with (
                            self.subTest(scale=scale, height=height, om=om, show_alt=show_alt),
                            patch.dict(ws.FEATURES, {"ALT_PREDICTIONS": show_alt}),
                            patch.object(ws, "_hourly_series", side_effect=[(times, om), (times, nws)]),
                            patch.object(ws, "draw_text", wraps=ws.draw_text) as text,
                        ):
                            ws.draw_hourly_widget(screen, ws.AppState(), fonts, 80, 40, h=height)
                        value_rects, other_rects = [], []
                        for call in text.call_args_list:
                            _, label, font, color, x, y = call.args
                            image = font.render(label, True, color)
                            logical = image.get_rect(**{call.kwargs.get("anchor", "topleft"): (x, y)})
                            rect = ws.pygame.Rect(screen.point(logical.topleft), image.surface.get_size())
                            (value_rects if label.endswith("°") else other_rects).append(rect)
                        self.assertEqual(len(value_rects), 16 if show_alt else 8)
                        for i, rect in enumerate(value_rects):
                            self.assertGreaterEqual(rect.left, screen.point((82, 0))[0])
                            self.assertLessEqual(rect.right, screen.point((518, 0))[0])
                            self.assertGreaterEqual(rect.top, screen.point((0, 72))[1])
                            self.assertLessEqual(rect.bottom, screen.point((0, 40 + height - 22))[1])
                            self.assertFalse(any(rect.colliderect(other) for other in value_rects[i + 1:] + other_rects))
                        legend = [call for call in text.call_args_list if call.args[1] in ("Open-Meteo", "NWS")]
                        self.assertEqual(len(legend), 2 if show_alt else 0)
                        if show_alt:
                            title_rects = other_rects[:1] + other_rects[-2:]
                            self.assertFalse(any(a.colliderect(b) for i, a in enumerate(title_rects)
                                                 for b in title_rects[i + 1:]))

    def test_temperature_chart_rejects_space_too_small_for_two_labels(self):
        ws.pygame.font.init()
        font_path = os.path.join(os.path.dirname(ws.__file__), "assets", "LiberationSans-Regular.ttf")
        font = ws.pygame.font.Font(font_path, 20)
        label_font = ws.pygame.font.Font(font_path, 18)
        times = [f"2026-12-04T{hour:02}:00" for hour in range(8, 10)]
        with (
            patch.dict(ws.FEATURES, {"ALT_PREDICTIONS": True}),
            patch.object(ws, "_hourly_series", side_effect=[(times, [60, 60]), (times, [60, 60])]),
            patch.object(ws, "draw_text") as text,
            patch.object(ws._Draw, "rect"),
        ):
            ws.draw_hourly_widget(MagicMock(), ws.AppState(), {"tiny": font, "chart_label": label_font}, 80, 40, h=94)
        self.assertIn("Panel too small", [call.args[1] for call in text.call_args_list])
        self.assertFalse(any(call.args[1].endswith("°") for call in text.call_args_list))

    def test_rain_widget_draws_bars_again(self):
        ws.pygame.font.init()
        font = ws.pygame.font.Font(None, 20)
        with (
            patch.dict(ws.FEATURES, {"ALT_PREDICTIONS": False}),
            patch.object(ws, "_hourly_series", return_value=(
                ["2026-12-04T08:00", "2026-12-04T09:00"], [10, 50]
            )),
            patch.object(ws, "draw_text"),
            patch.object(ws._Draw, "rect") as rect,
            patch.object(ws._Draw, "line"),
        ):
            ws.draw_hourly_precip_widget(
                MagicMock(), ws.AppState(), {"tiny": font, "small": font}, 80, 310
            )
        self.assertEqual([c.args[1] for c in rect.call_args_list].count(ws.TEXT_BRIGHT), 2)

    def test_rain_widget_hides_zero_labels_for_both_sources(self):
        ws.pygame.font.init()
        font = ws.pygame.font.Font(None, 20)
        times = [f"2026-12-04T{hour:02}:00" for hour in range(8, 13)]
        for show_alt in (False, True):
            with (
                self.subTest(show_alt=show_alt),
                patch.dict(ws.FEATURES, {"ALT_PREDICTIONS": show_alt}),
                patch.object(ws, "_hourly_series", side_effect=[
                    (times, [0, 1, 0, 10, 0.1]),
                    (times, [1, 0, 0, 10, 2]),
                ]),
                patch.object(ws, "draw_text") as text,
                patch.object(ws._Draw, "rect") as rect,
                patch.object(ws._Draw, "line") as line,
            ):
                ws.draw_hourly_precip_widget(
                    MagicMock(), ws.AppState(), {"tiny": font, "small": font}, 80, 310
                )
            labels = [c for c in text.call_args_list if c.args[1].endswith("%")]
            self.assertEqual([c.args[1] for c in labels],
                             ["1%", "1%", "10%", "10%", "2%"] if show_alt else ["1%", "10%"])
            self.assertTrue(all(c.kwargs["anchor"] == "midbottom" for c in labels if c.args[1] == "1%"))
            self.assertEqual([c.args[3] for c in labels],
                             [ws.GOLD, ws.TEXT_BRIGHT, ws.TEXT_BRIGHT, ws.GOLD, ws.GOLD]
                             if show_alt else [ws.TEXT_BRIGHT, ws.TEXT_BRIGHT])
            self.assertEqual([c.args[1] for c in rect.call_args_list].count(ws.TEXT_BRIGHT), 5)
            self.assertEqual(rect.call_count, 21 if show_alt else 8)
            if show_alt:
                self.assertEqual([c.args[1] for c in rect.call_args_list].count(ws.GOLD), 5)
                self.assertTrue(any(c.args[1] == ws.TEXT_BRIGHT and c.args[-1] == 3 for c in line.call_args_list))

    def test_rain_axis_labels_all_eight_bar_groups(self):
        ws.pygame.font.init()
        font = ws.pygame.font.Font(None, 20)
        times = [f"2026-12-04T{hour:02}:00" for hour in range(8, 16)]
        with (
            patch.dict(ws.FEATURES, {"ALT_PREDICTIONS": False}),
            patch.object(ws, "_hourly_series", return_value=(times, [10] * 8)),
            patch.object(ws, "draw_text") as text,
            patch.object(ws._Draw, "rect"),
            patch.object(ws._Draw, "line"),
        ):
            ws.draw_hourly_precip_widget(
                MagicMock(), ws.AppState(), {"tiny": font, "small": font}, 80, 310
            )
        labels = [c for c in text.call_args_list if c.kwargs.get("anchor") == "midtop"]
        self.assertEqual([c.args[1] for c in labels],
                         ["8a", "9a", "10a", "11a", "12p", "1p", "2p", "3p"])
        self.assertEqual([c.args[4] for c in labels],
                         [90 + int((i + 0.5) * 418 / 8) for i in range(8)])

    def test_rain_values_stay_clear_of_each_other_and_axis(self):
        ws.pygame.font.init()
        font_path = os.path.join(os.path.dirname(ws.__file__), "assets", "LiberationSans-Regular.ttf")
        times = [f"2026-12-04T{hour:02}:00" for hour in range(8, 16)]
        forecasts = (
            ([1, 1, 3, 1, 1, 2, 2, 3], [1, 1, 1, 1, 1, 2, 1, 2]),
            ([100] * 8, [100] * 8),
            ([1, 20, 50, 80, 99, 2, 70, 40], [3, 21, 48, 78, 100, 4, 60, 42]),
        )
        for scale in (0.5, 1, 1.5, 2):
            screen = ws._RenderSurface(
                ws.pygame.Surface((round(600 * scale), round(500 * scale))), (600, 500)
            )
            fonts = {"tiny": ws._RenderFont(font_path, 20, scale),
                     "chart_label": ws._RenderFont(font_path, 18, scale)}
            for height in (150, 200, 400):
                for om, nws in forecasts:
                    with (
                        self.subTest(scale=scale, height=height, om=om),
                        patch.dict(ws.FEATURES, {"ALT_PREDICTIONS": True}),
                        patch.object(ws, "_hourly_series", side_effect=[(times, om), (times, nws)]),
                        patch.object(ws, "draw_text", wraps=ws.draw_text) as text,
                    ):
                        ws.draw_hourly_precip_widget(screen, ws.AppState(), fonts, 80, 40, h=height)
                    value_rects, other_rects = [], []
                    for call in text.call_args_list:
                        _, label, font, color, x, y = call.args
                        image = font.render(label, True, color)
                        logical = image.get_rect(**{call.kwargs.get("anchor", "topleft"): (x, y)})
                        rect = ws.pygame.Rect(screen.point(logical.topleft), image.surface.get_size())
                        (value_rects if label.endswith("%") else other_rects).append(rect)
                    self.assertEqual(len(value_rects), 16)
                    for i, rect in enumerate(value_rects):
                        self.assertGreaterEqual(rect.top, screen.point((0, 40 + 34))[1])
                        self.assertLessEqual(rect.bottom, screen.point((0, 40 + height - 24))[1])
                        self.assertFalse(any(rect.colliderect(other) for other in value_rects[i + 1:] + other_rects))

    def test_short_rain_bars_do_not_extend_into_axis(self):
        ws.pygame.font.init()
        font_path = os.path.join(os.path.dirname(ws.__file__), "assets", "LiberationSans-Regular.ttf")
        times = [f"2026-12-04T{hour:02}:00" for hour in range(8, 16)]
        for scale in (1, 2, 3):
            with self.subTest(scale=scale):
                surface = ws.pygame.Surface((600 * scale, 300 * scale))
                screen = ws._RenderSurface(surface, (600, 300))
                fonts = {"tiny": ws._RenderFont(font_path, 20, scale),
                         "chart_label": ws._RenderFont(font_path, 18, scale)}
                with (
                    patch.dict(ws.FEATURES, {"ALT_PREDICTIONS": True}),
                    patch.object(ws, "_hourly_series", side_effect=[(times, [1] * 8), (times, [1] * 8)]),
                ):
                    ws.draw_hourly_precip_widget(screen, ws.AppState(), fonts, 80, 40, h=230)
                bar_x = 90 + int(0.5 * 418 / 8) + 2
                area = ws.pygame.Rect(*screen.point((bar_x, 40 + 230 - 24 + 1)),
                                      *screen.point((18, 8)))
                self.assertFalse(any(surface.get_at((x, y))[:3] == ws.GOLD
                                     for x in range(area.left, area.right)
                                     for y in range(area.top, area.bottom)))


class LiveSensorTests(unittest.TestCase):
    def test_weather_update_requests_ten_days_and_saves_current_temperature(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(ws, "SENSOR_HISTORY_PATH", pathlib.Path(directory) / "sensor.db"),
            patch.dict(ws.FEATURES, {"LOCAL_SENSOR": True, "ALT_PREDICTIONS": False}),
            patch.object(ws.time, "time", return_value=200000) as now,
            patch.object(ws, "_resolve_nws_endpoints", return_value=("forecast", "station", "America/New_York")),
            patch.object(ws, "_cached_fetch", return_value=b'{"current":{"temperature_2m":65}}') as fetch,
            patch.object(ws, "_fetch_nws_hilo", return_value={}),
        ):
            state = ws.AppState()
            state._do_update_weather()
            self.assertIn("forecast_days=10", fetch.call_args.args[0])
            self.assertEqual(ws.AppState().meteo_history, [(200000, 65.0)])
            now.return_value += ws.SENSOR_HISTORY_SECONDS + 1
            state._do_update_weather()
            self.assertEqual(len(ws.AppState().meteo_history), 1)
            with patch.object(ws, "LATITUDE", 1):
                self.assertEqual(ws.AppState().meteo_history, [])

    def test_comparison_graph_uses_both_sources_for_scale(self):
        state = ws.AppState()
        state.sensor_history = [(1000, 60, 50)]
        state.meteo_history = [(1000, 80)]
        with (
            patch.object(ws.time, "time", return_value=1000),
            patch.object(ws, "draw_text") as text,
            patch.object(ws._Draw, "rect"),
            patch.object(ws._Draw, "circle") as circle,
        ):
            ws.draw_sensor_widget(MagicMock(), state, {"tiny": MagicMock(), "small": MagicMock()}, 80, 310)
        labels = [c.args[1] for c in text.call_args_list]
        self.assertIn("40°", labels)
        self.assertIn("100°", labels)
        self.assertEqual([c.args[1] for c in circle.call_args_list], [ws.GOLD, ws.ACCENT])
        state.sensor_history = []
        with (
            patch.object(ws.time, "time", return_value=1000),
            patch.object(ws, "draw_text") as text,
            patch.object(ws._Draw, "rect"),
            patch.object(ws._Draw, "circle"),
        ):
            ws.draw_sensor_widget(MagicMock(), state, {"tiny": MagicMock(), "small": MagicMock()}, 80, 310)
        self.assertFalse(any(c.args[1] == "No temperature data" for c in text.call_args_list))

    def test_feature_and_url_are_read_from_settings(self):
        def read_config(config, path):
            _read_test_config(config, path)
            config.read_dict({
                "FEATURES": {"LOCAL_SENSOR": "http://sensor.example/readings"},
            })

        with (
            patch("pathlib.Path.exists", return_value=True),
            patch("configparser.ConfigParser.read", read_config),
            patch("os.makedirs"),
        ):
            app = runpy.run_path(ws.__file__)
        self.assertTrue(app["FEATURES"]["LOCAL_SENSOR"])
        self.assertEqual(app["SENSOR_URL"], "http://sensor.example/readings")

    def test_missing_url_does_not_make_a_request(self):
        with (
            patch.dict(ws.FEATURES, {"LOCAL_SENSOR": False}),
            patch.object(ws, "SENSOR_URL", ""),
            patch.object(ws.urllib.request, "urlopen") as fetch,
        ):
            state = ws.AppState()
            state.update_sensor()
        fetch.assert_not_called()
        self.assertIsNone(state.sensor_reading)

    def test_sensor_history_survives_restart_and_expires(self):
        response = MagicMock()
        response.__enter__.return_value.read.return_value = (
            b'{"temperature_c":20,"temperature_f":68,"humidity_percent":54}'
        )
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(ws, "SENSOR_HISTORY_PATH", pathlib.Path(directory) / "sensor.db"),
            patch.object(ws, "SENSOR_URL", "http://sensor"),
            patch.dict(ws.FEATURES, {"LOCAL_SENSOR": True}),
            patch.object(ws.urllib.request, "urlopen", return_value=response) as fetch,
            patch.object(ws.time, "time", return_value=200000) as now,
        ):
            state = ws.AppState()
            state.update_sensor()
            self.assertEqual(state.sensor_reading, (200000, 68.0, 54.0))
            fetch.assert_called_once_with("http://sensor", timeout=5)
            self.assertEqual(ws.AppState().sensor_history, [(200000, 68.0, 54.0)])
            now.return_value += ws.SENSOR_HISTORY_SECONDS + 1
            state.update_sensor()
            self.assertEqual(len(state.sensor_history), 1)
            self.assertEqual(ws.AppState().sensor_history, state.sensor_history)
            with patch.object(ws, "SENSOR_URL", "http://other-sensor"):
                self.assertEqual(ws.AppState().sensor_history, [])

    def test_bad_readings_and_network_errors_clear_current_without_losing_history(self):
        response = MagicMock()
        with (
            patch.dict(ws.FEATURES, {"LOCAL_SENSOR": False}),
            patch.object(ws, "SENSOR_URL", "http://sensor"),
            patch.object(ws.urllib.request, "urlopen", return_value=response) as fetch,
        ):
            state = ws.AppState()
            state.sensor_history = [(1, 68, 54)]
            for payload in (
                b'{"temperature_f":68,"humidity_percent":101}',
                b'{"temperature_f":NaN,"humidity_percent":54}',
                b'{"temperature_f":true,"humidity_percent":54}',
                b'{"temperature_f":1e300,"humidity_percent":54}',
                b'{"temperature_f":68}',
                b'invalid',
            ):
                with self.subTest(payload=payload):
                    state.sensor_reading = (1, 68, 54)
                    response.__enter__.return_value.read.return_value = payload
                    state.update_sensor()
                    self.assertIsNone(state.sensor_reading)
                    self.assertEqual(state.sensor_history, [(1, 68, 54)])
            fetch.side_effect = TimeoutError("offline")
            state.update_sensor()
            self.assertIsNone(state.sensor_reading)
            self.assertFalse(state._sensor_running)

    def test_sensor_recovers_after_failed_request(self):
        response = MagicMock()
        response.__enter__.return_value.read.return_value = b'{"temperature_f":70,"humidity_percent":55}'
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(ws, "SENSOR_HISTORY_PATH", pathlib.Path(directory) / "sensor.db"),
            patch.object(ws, "SENSOR_URL", "http://sensor"),
            patch.dict(ws.FEATURES, {"LOCAL_SENSOR": True}),
            patch.object(ws.urllib.request, "urlopen", side_effect=[RuntimeError("offline"), response]),
            patch.object(ws.time, "time", return_value=200000),
        ):
            state = ws.AppState()
            state.sensor_reading = (199900, 68, 54)
            state.update_sensor()
            self.assertIsNone(state.sensor_reading)
            self.assertFalse(state._sensor_running)
            state.screen_dirty = False
            state.update_sensor()
            self.assertEqual(state.sensor_reading, (200000, 70.0, 55.0))
            self.assertTrue(state.screen_dirty)
            self.assertEqual(ws.AppState().sensor_history, [state.sensor_reading])

    def test_failed_sensor_retries_sooner_and_success_restores_normal_interval(self):
        state = ws.AppState()
        state.last_sensor_upd = 100
        with patch.dict(ws.FEATURES, {"LOCAL_SENSOR": True}):
            self.assertFalse(ws._sensor_update_due(state, 109))
            self.assertTrue(ws._sensor_update_due(state, 110))
            state._sensor_running = True
            self.assertFalse(ws._sensor_update_due(state, 200))
            state._sensor_running = False
            state.sensor_reading = (1000, 70, 55)
            self.assertFalse(ws._sensor_update_due(state, 159))
            self.assertTrue(ws._sensor_update_due(state, 160))
        with patch.dict(ws.FEATURES, {"LOCAL_SENSOR": False}):
            self.assertFalse(ws._sensor_update_due(state, 200))

    def test_disabled_feature_does_not_open_history(self):
        with (
            patch.dict(ws.FEATURES, {"LOCAL_SENSOR": False}),
            patch.object(ws.AppState, "_sensor_db") as database,
        ):
            ws.AppState()
        database.assert_not_called()

    def test_live_and_stale_display_without_forecast(self):
        class StopDrawing(Exception):
            pass

        state = ws.AppState()
        state.sensor_reading = (1000, 68, 54)
        screen = MagicMock()
        screen.get_size.return_value = (1920, 1080)
        fonts = {key: MagicMock() for key in ("medium", "large", "small", "huge", "tiny")}
        fonts["huge"].render.return_value.get_width.return_value = 200
        with (
            patch.dict(ws.FEATURES, {"LOCAL_SENSOR": True}),
            patch.object(ws.time, "time", return_value=1000) as now,
            patch.object(ws, "draw_text") as text,
            patch.object(ws, "draw_map", side_effect=StopDrawing),
        ):
            with self.assertRaises(StopDrawing):
                ws.draw_screen(screen, state, fonts, 0)
            self.assertEqual(fonts["huge"].render.call_args.args[0], "--°")
            text.assert_any_call(screen, "68°", fonts["tiny"], ws.ACCENT, 235, 254, anchor="topright")
            text.assert_any_call(screen, "|  Humidity 54%", fonts["tiny"], ws.ACCENT, 246, 254)
            now.return_value += ws.SENSOR_STALE_SECONDS + 1
            with self.assertRaises(StopDrawing):
                ws.draw_screen(screen, state, fonts, 0)
            self.assertEqual(fonts["huge"].render.call_args.args[0], "--°")
            text.assert_any_call(screen, "--°", fonts["tiny"], ws.ACCENT, 235, 254, anchor="topright")
            text.assert_any_call(screen, "|  Humidity --%", fonts["tiny"], ws.ACCENT, 246, 254)

    def test_all_widgets_fit_with_sensor_enabled(self):
        for sensor in (False, True):
            with self.subTest(sensor=sensor), patch.dict(
                ws.FEATURES, {key: sensor if key == "LOCAL_SENSOR" else True for key in ws.FEATURES}
            ):
                layout = ws._left_column_layout()
            self.assertNotIn("LOCAL_SENSOR", [key for key, _, _ in layout])
            self.assertLessEqual(layout[-1][1] + layout[-1][2], ws._COL_Y_BOT)
            for (_, y, h), (_, next_y, _) in zip(layout, layout[1:]):
                self.assertLessEqual(y + h, next_y)

    def test_sensor_does_not_use_left_column_space(self):
        features = {key: key in ("HOURLY_PRECIP", "LOCAL_SENSOR") for key in ws.FEATURES}
        with patch.dict(ws.FEATURES, features, clear=True):
            layout = {key: h for key, _, h in ws._left_column_layout()}
        self.assertEqual(layout, {"HOURLY_PRECIP": 400})

    def test_chart_draws_history_and_does_not_connect_outages(self):
        state = ws.AppState()
        state.sensor_history = [(100, 60, 50), (160, 62, 51), (500, 70, 52)]
        with (
            patch.object(ws.time, "time", return_value=500),
            patch.object(ws, "draw_text"),
            patch.object(ws._Draw, "rect"),
            patch.object(ws._Draw, "line") as line,
            patch.object(ws._Draw, "circle") as circle,
        ):
            ws.draw_sensor_widget(MagicMock(), state, {"tiny": MagicMock(), "small": MagicMock()}, 80, 310)
        self.assertEqual(line.call_count, 1)
        self.assertEqual(circle.call_count, 2)

    def test_chart_scales_time_axis_to_available_history(self):
        state = ws.AppState()
        now = 100000
        fonts = {"tiny": MagicMock(), "small": MagicMock()}
        for age, expected_label, min_width in ((300, "1h ago", 30), (86340, "24h ago", 400)):
            with self.subTest(age=age):
                state.sensor_history = [(now - age, 60, 50), (now, 62, 51)]
                with (
                    patch.object(ws.time, "time", return_value=now),
                    patch.object(ws, "draw_text") as text,
                    patch.object(ws._Draw, "rect"),
                    patch.object(ws._Draw, "circle") as circle,
                ):
                    ws.draw_sensor_widget(MagicMock(), state, fonts, 80, 310)
                start = circle.call_args_list[0].args[2][0]
                end = circle.call_args_list[1].args[2][0]
                self.assertGreaterEqual(end - start, min_width)
                self.assertTrue(any(c.args[1] == expected_label for c in text.call_args_list))

    def test_chart_temperature_scale_expands_for_extremes(self):
        state = ws.AppState()
        fonts = {"tiny": MagicMock(), "small": MagicMock()}
        for temp, low, high, expected_y in (
            (55, "35°", "75°", 383),
            (-10.5, "-31°", "10°", 383),
            (120.5, "100°", "141°", 383),
        ):
            with self.subTest(temp=temp):
                state.sensor_history = [(1000, temp, 50)]
                with (
                    patch.object(ws.time, "time", return_value=1000),
                    patch.object(ws, "draw_text") as text,
                    patch.object(ws._Draw, "rect"),
                    patch.object(ws._Draw, "circle") as circle,
                ):
                    ws.draw_sensor_widget(MagicMock(), state, fonts, 80, 310)
                labels = [call.args[1] for call in text.call_args_list]
                self.assertIn(low, labels)
                self.assertIn(high, labels)
                self.assertEqual(circle.call_args.args[2][1], expected_y)

    def test_chart_labels_nearest_reading_at_each_hour_without_filling_gaps(self):
        state = ws.AppState()
        hour = int(ws.datetime.fromtimestamp(200000).replace(
            minute=0, second=0, microsecond=0
        ).timestamp())
        state.sensor_history = [
            (hour + 20, 57, 50),
            (hour + 3600 - 50, 65, 50),
            (hour + 3600 + 20, 68, 50),
            (hour + 3 * 3600 + 20, 75, 50),
        ]
        with (
            patch.object(ws.time, "time", return_value=hour + 4 * 3600 - 1),
            patch.object(ws, "draw_text") as text,
            patch.object(ws._Draw, "rect"),
            patch.object(ws._Draw, "circle"),
            patch.object(ws._Draw, "line"),
        ):
            ws.draw_sensor_widget(MagicMock(), state, {"tiny": MagicMock(), "small": MagicMock()}, 80, 310)
        annotations = [call for call in text.call_args_list
                       if call.args[3] == ws.ACCENT and call.kwargs.get("anchor") == "midtop"]
        self.assertEqual([call.args[1] for call in annotations], ["57°", "68°", "75°"])
        xs = [call.args[4] for call in annotations]
        self.assertLess(xs[0], xs[1])
        self.assertLess(xs[1], xs[2])


class RemovedFeatureTests(unittest.TestCase):
    def test_old_settings_do_not_change_the_remaining_widgets(self):
        def read_legacy_config(config, path):
            _read_test_config(config, path)
            config.read_dict({
                "FEATURES": {"RAM_PRICE": "unused", "NFLSTATS": "unused"},
                "NFLSTATS": {"API-KEY": "unused-key"},
            })

        with (
            patch("pathlib.Path.exists", return_value=True),
            patch("configparser.ConfigParser.read", read_legacy_config),
            patch("os.makedirs"),
        ):
            legacy = runpy.run_path(ws.__file__)
        self.assertEqual(legacy["_left_column_layout"](), ws._left_column_layout())

    def test_removed_widgets_do_not_reserve_column_space(self):
        features = {key: False for key in ws.FEATURES}
        features.update({"RAM_PRICE": True, "NFLSTATS": True})
        with patch.dict(ws.FEATURES, features, clear=True):
            self.assertEqual(ws._left_column_layout(), [])


class CoordinateTideTests(unittest.TestCase):
    def test_selects_nearest_station_by_great_circle_distance(self):
        cases = [
            (38.5003345, -76.5038636, (38.465, -76.4733), (38.6867, -76.537)),
            (0, 179.9, (0, -179.9), (0, 179)),
            (80, 0, (80, 10), (78, 0)),
        ]
        for lat, lon, near, far in cases:
            with self.subTest(location=(lat, lon)):
                stations = [
                    {"id": "far", "lat": far[0], "lng": far[1]},
                    {"id": "near", "lat": near[0], "lng": near[1]},
                ]
                with (
                    patch.object(ws, "LATITUDE", lat),
                    patch.object(ws, "LONGITUDE", lon),
                    patch.object(ws, "safe_fetch", return_value=json.dumps({"stations": stations}).encode()),
                ):
                    self.assertEqual(ws._resolve_tide_station()["id"], "near")

    def test_coordinate_tides_take_priority_and_reuse_station(self):
        station = {"id": "8577004", "name": "Long Beach", "lat": 38.465, "lng": -76.4733}
        prediction = {"t": "2026-10-25 02:26", "v": "1.279", "type": "H"}
        for osv_enabled in (False, True):
            with self.subTest(osv_enabled=osv_enabled):
                state = ws.AppState()
                with (
                    patch.dict(ws.FEATURES, {"COORDINATE_TIDES": True, "OSV_TIDES": osv_enabled}),
                    patch.object(ws, "safe_fetch", side_effect=[
                        json.dumps({"stations": [station]}).encode(),
                        json.dumps({"predictions": [prediction]}).encode(),
                        json.dumps({"predictions": [prediction]}).encode(),
                    ]) as fetch,
                ):
                    state.update_tides()
                    state.update_tides()
                self.assertEqual(fetch.call_count, 3)
                for call in fetch.call_args_list[1:]:
                    self.assertIn("station=8577004&", call.args[0])
                self.assertEqual(state.tide_station, station)
                self.assertEqual(state.tides, [{**prediction, "v": 1.279}])

    def test_osv_tides_keep_fixed_station(self):
        with (
            patch.dict(ws.FEATURES, {"COORDINATE_TIDES": False, "OSV_TIDES": True}),
            patch.object(ws, "safe_fetch", return_value=b'{"predictions": []}') as fetch,
        ):
            ws.AppState().update_tides()
        fetch.assert_called_once()
        self.assertIn("station=8570283&", fetch.call_args.args[0])

    def test_station_failure_does_not_fall_back_to_osv(self):
        for raw in (None, "RATE_LIMITED", b'{"stations": []}', b'invalid json'):
            with self.subTest(raw=raw):
                state = ws.AppState()
                with (
                    patch.dict(ws.FEATURES, {"COORDINATE_TIDES": True, "OSV_TIDES": True}),
                    patch.object(ws, "safe_fetch", return_value=raw) as fetch,
                    self.assertRaises(ValueError),
                ):
                    state.update_tides()
                fetch.assert_called_once()
                self.assertIsNone(state.tide_station)
                self.assertFalse(state._tide_running)

    def test_layout_has_one_chart_when_either_feature_is_enabled(self):
        for coordinate, osv in ((False, False), (True, False), (False, True), (True, True)):
            with self.subTest(coordinate=coordinate, osv=osv), patch.dict(
                ws.FEATURES, {"COORDINATE_TIDES": coordinate, "OSV_TIDES": osv}
            ):
                keys = [key for key, _, _ in ws._left_column_layout()]
                self.assertEqual(keys.count("OSV_TIDES"), int(coordinate or osv))

    def test_chart_title_uses_selected_station(self):
        state = ws.AppState()
        state.tide_station = {"id": "8577004", "name": "Long Beach"}
        fonts = {"tiny": MagicMock(), "small": MagicMock()}
        with (
            patch.dict(ws.FEATURES, {"COORDINATE_TIDES": True}),
            patch.object(ws, "draw_text") as draw,
        ):
            ws.draw_tide_widget(MagicMock(), state, fonts, 60, 350)
        self.assertEqual(draw.call_args_list[0].args[1], "Tides: Long Beach")


class DailyTemperatureTests(unittest.TestCase):
    def setUp(self):
        self.daily = {
            "time": ["2026-10-22", "2026-10-23"],
            "temperature_2m_max": [68.2, 65.4],
            "temperature_2m_min": [42.7, 44.6],
        }

    def test_today_uses_full_day_instead_of_partial_nws_values(self):
        for nws in ((39, 43), (39, None), (50, 43)):
            with self.subTest(nws=nws):
                self.assertEqual(
                    ws._daily_temperatures(self.daily, 0, {"2026-10-22": nws}),
                    (68, 43),
                )

    def test_future_uses_valid_nws_pair(self):
        self.assertEqual(
            ws._daily_temperatures(self.daily, 1, {"2026-10-23": (63, 41)}),
            (63, 41),
        )

    def test_future_rejects_inverted_or_incomplete_nws_pairs(self):
        for nws in ((39, 43), (39, None), (None, 70), (None, None)):
            with self.subTest(nws=nws):
                self.assertEqual(
                    ws._daily_temperatures(self.daily, 1, {"2026-10-23": nws}),
                    (65, 45),
                )
        self.assertEqual(ws._daily_temperatures(self.daily, 1, {}), (65, 45))


if __name__ == "__main__":
    unittest.main()
