import json
import os
import tempfile
import time
import unittest
from datetime import datetime
from unittest.mock import patch

os.environ.setdefault("SDL_VIDEODRIVER", "dummy")
os.environ.setdefault("SDL_AUDIODRIVER", "dummy")

with tempfile.TemporaryDirectory() as home:
    with open(os.path.join(home, "ws-settings.ini"), "w") as settings:
        settings.write("[LOCATION]\nLATITUDE=39.46\nLONGITUDE=-77.40\nNAME=Test\n")
    with patch.dict(os.environ, {"HOME": home}):
        import weather_station as ws


class WeatherDisplayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        ws.pygame.init()
        cls.screen = ws.pygame.display.set_mode((ws.SCREEN_W, ws.SCREEN_H))
        font = ws.pygame.font.Font(None, 20)
        cls.fonts = {key: font for key in ("huge", "large", "medium", "small", "tiny", "compact", "compact_bold")}

    @classmethod
    def tearDownClass(cls):
        ws.pygame.quit()

    def test_weather_request_includes_fahrenheit_apparent_temperature(self):
        state = ws.AppState()
        data = {"current": {"temperature_2m": 70, "apparent_temperature": 65, "weather_code": 0}}
        with patch.object(ws, "_resolve_nws_endpoints", return_value=("forecast", "stations", "America/New_York")), \
                patch.object(ws, "_cached_fetch", return_value=json.dumps(data).encode()) as fetch, \
                patch.object(ws, "_fetch_nws_hilo", return_value={}):
            state.update_weather()
        url = fetch.call_args.args[0]
        self.assertIn("apparent_temperature", url)
        self.assertIn("temperature_unit=fahrenheit", url)
        self.assertEqual(state.weather["current"]["apparent_temperature"], 65)

    def test_feels_like_value_and_missing_value(self):
        state = ws.AppState()
        state.motd_last_cycle = time.time()
        ui = {"targets": [], "selected": None, "scroll": 0,
              "operator_visibility": {"MARC": True, "AMTRAK": True}, "military_time": False}
        for value, expected in ((65.7, "Feels like 66°"), (0, "Feels like 0°"), (None, "Feels like --")):
            with self.subTest(value=value):
                state.weather = {"current": {"temperature_2m": 70, "weather_code": 0, "apparent_temperature": value}}
                with patch.object(ws, "draw_text", wraps=ws.draw_text) as draw:
                    ws.draw_screen(self.screen, state, self.fonts, 0, ui)
                self.assertIn(expected, [call.args[1] for call in draw.call_args_list])

    def test_clock_padding_for_am_and_pm(self):
        state = ws.AppState()
        state.motd_last_cycle = time.time()
        ui = {"targets": [], "selected": None, "scroll": 0,
              "operator_visibility": {"MARC": True, "AMTRAK": True}, "military_time": False}
        for hour, expected in ((0, "12:30 AM"), (6, "06:30 AM"),
                               (12, "12:30 PM"), (18, "6:30 PM"), (23, "11:30 PM")):
            with self.subTest(hour=hour), \
                    patch.object(ws, "datetime", wraps=datetime) as mock_datetime, \
                    patch.object(ws, "draw_text", wraps=ws.draw_text) as draw:
                mock_datetime.now.return_value = datetime(2026, 12, 14, hour, 30)
                ui["military_time"] = False
                ws.draw_screen(self.screen, state, self.fonts, 0, ui)
                self.assertIn(expected, [call.args[1] for call in draw.call_args_list])
                ui["military_time"] = True
                draw.reset_mock()
                ws.draw_screen(self.screen, state, self.fonts, 0, ui)
                self.assertIn(f"{hour:02d}:30", [call.args[1] for call in draw.call_args_list])

    def test_time_toggle_updates_weather_widgets(self):
        state = ws.AppState()
        state.motd_last_cycle = time.time()
        today = datetime.now().strftime("%Y-%m-%d")
        state.weather = {"current": {}, "daily": {
            "sunrise": [f"{today}T00:05"], "sunset": [f"{today}T13:05"],
        }}
        state.tides = [{"t": f"{today} 13:10", "v": 2.0, "type": "H"}]
        state.osv_count = 10
        state.osv_reported_at = datetime(2026, 1, 1, 13, 15)
        ui = {"targets": [], "selected": None, "scroll": 0,
              "operator_visibility": {"MARC": True, "AMTRAK": True}, "military_time": False}
        layout = [(key, 350, 200) for key in (
            "SUNTIME", "OSV_TIDES", "OSV_COUNT", "HOURLY_FORECAST", "HOURLY_PRECIP",
        )]
        hourly = ([f"{today}T00:00", f"{today}T13:00"], [10, 20])
        with patch.object(ws, "_left_column_layout", return_value=layout), \
                patch.object(ws, "_hourly_series", return_value=hourly), \
                patch.object(ws, "draw_text", wraps=ws.draw_text) as draw:
            ws.draw_screen(self.screen, state, self.fonts, 0, ui)
            labels = [call.args[1] for call in draw.call_args_list]
            for label in ("↑ 12:05 AM", "↓ 1:05 PM", "H 2.0ft 1:10p", "as of 1:15 PM"):
                self.assertIn(label, labels)
            self.assertGreaterEqual(labels.count("1p"), 2)

            event = ws.pygame.event.Event(ws.pygame.MOUSEBUTTONDOWN, button=1, pos=ui["clock_control"].center)
            self.assertTrue(ws._handle_map_zoom_event(event, state, ui))
            draw.reset_mock()
            ws.draw_screen(self.screen, state, self.fonts, 0, ui)
            labels = [call.args[1] for call in draw.call_args_list]
            for label in ("↑ 00:05", "↓ 13:05", "H 2.0ft 13:10", "as of 13:15", "24"):
                self.assertIn(label, labels)
            self.assertGreaterEqual(labels.count("13"), 2)
            self.assertNotIn("13:00", labels)

            self.assertTrue(ws._handle_map_zoom_event(event, state, ui))
            draw.reset_mock()
            ws.draw_screen(self.screen, state, self.fonts, 0, ui)
            self.assertIn("↓ 1:05 PM", [call.args[1] for call in draw.call_args_list])


if __name__ == "__main__":
    unittest.main()
