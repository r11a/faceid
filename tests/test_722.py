"""7.2.2: Frigate and MQTT are optional. Without them FaceID starts normally (no setup
mode); every Frigate call fails at once without a network request, and no MQTT client is made."""
import logging
import unittest
from types import SimpleNamespace
from unittest import mock

import requests

from app import setup_wizard as setup
from app.frigate_api import FrigateAPI
from app.mqtt_listener import EventProcessor


class NoFrigateTests(unittest.TestCase):
    def test_no_connection_is_required(self):
        for cfg in ({"frigate": {"url": ""}, "mqtt": {"host": "core-mosquitto"}},
                    {"mqtt": {"host": "core-mosquitto"}}, {"frigate": {"url": "http://f:5000"}, "mqtt": {}}, {}):
            self.assertEqual(setup.missing_connections(cfg), [])
        self.assertTrue(setup.frigate_configured({"frigate": {"url": "http://f:5000"}}))
        self.assertFalse(setup.frigate_configured({"frigate": {"url": ""}}))
        self.assertFalse(setup.frigate_configured({}))

    def _start(self, mqtt_cfg):
        processor = mock.MagicMock()
        processor.cfg = {"mqtt": mqtt_cfg}
        processor.prefix = "faceid"
        processor.client = None
        processor.audit = None
        processor.poll_interval = 0
        with mock.patch("app.mqtt_listener.mqtt.Client") as client_cls, \
                mock.patch("app.mqtt_listener.threading.Thread"):
            EventProcessor.start(processor)
        return processor, client_cls

    def test_without_a_broker_no_client_and_the_wakeup_still_starts(self):
        processor, client_cls = self._start({"host": ""})
        client_cls.assert_not_called()
        self.assertIsNone(processor.client)
        processor.stream_observations.native.start.assert_called_once()
        processor.stream_observations.set_online.assert_not_called()
        self.assertEqual(EventProcessor.mqtt_health(processor), {"connected": False, "configured": False})

    def test_with_a_broker_the_client_is_unchanged(self):
        processor, client_cls = self._start({"host": "core-mosquitto", "port": 1883, "user": "u", "password": "p"})
        client = client_cls.return_value
        self.assertIs(processor.client, client)
        client.username_pw_set.assert_called_once_with("u", "p")
        client.connect_async.assert_called_once_with("core-mosquitto", 1883, keepalive=60)
        client.loop_start.assert_called_once()
        processor.stream_observations.native.start.assert_called_once()

    def test_unconfigured_frigate_never_touches_the_network(self):
        api = FrigateAPI("", username="u", password="p")
        self.assertFalse(api.configured)
        with mock.patch.object(api.session, "request") as req, mock.patch.object(api.session, "post") as post:
            with self.assertRaises(requests.RequestException):
                api.request("GET", "/api/config")
            self.assertIsNone(api.config())
            self.assertEqual(api.cameras(), [])
            self.assertIsNone(api.snapshot("e1"))
            self.assertIsNone(api.event("e1"))
            self.assertIsNone(api.live_url("door"))
            status = api.connection_status()
            req.assert_not_called()
            post.assert_not_called()
        self.assertEqual((status["configured"], status["reachable"], status["error"]),
                         (False, False, "Frigate is not configured"))

    def test_configured_frigate_is_unchanged(self):
        api = FrigateAPI("http://frigate:5000/")
        self.assertTrue(api.configured)
        response = SimpleNamespace(status_code=200, close=lambda: None)
        with mock.patch.object(api.session, "request", return_value=response) as req:
            self.assertIs(api.request("GET", "/api/profile"), response)
        req.assert_called_once()
        self.assertEqual(req.call_args.args[1], "http://frigate:5000/api/profile")
        with mock.patch.object(api.session, "request", return_value=response):
            self.assertTrue(api.connection_status()["configured"])

    def test_startup_check_logs_not_configured_and_skips_request(self):
        frigate = FrigateAPI("")
        processor = SimpleNamespace(frigate=frigate, cfg={"frigate": {"url": ""}}, cameras=set())
        with mock.patch.object(frigate, "request") as req, self.assertLogs("faceid", logging.INFO) as logs:
            EventProcessor._check_frigate(processor)
        req.assert_not_called()
        self.assertTrue(any("Frigate is not configured" in line for line in logs.output))


if __name__ == "__main__":
    unittest.main()
