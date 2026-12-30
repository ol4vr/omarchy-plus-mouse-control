from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
LOADER = importlib.machinery.SourceFileLoader(
    "mouse_control", str(ROOT / "mouse-control")
)
SPEC = importlib.util.spec_from_loader(LOADER.name, LOADER)
assert SPEC is not None
mouse_control = importlib.util.module_from_spec(SPEC)
LOADER.exec_module(mouse_control)


def battery_device(
    device_id: str,
    battery: int | None,
    *,
    charging: bool | None = False,
    connected: bool = True,
) -> dict[str, object]:
    name = "Razer Naga V3 Pro" if device_id == "naga" else "Logitech PRO X Superlight"
    return {
        "id": device_id,
        "name": name,
        "connected": connected,
        "battery": battery,
        "charging": charging,
    }


class BusTests(unittest.TestCase):
    def test_activation_is_read_only_and_calls_stay_on_the_unique_owner(self):
        gio = mouse_control.Gio
        variant = mouse_control.GLib.Variant
        no_owner = gio.DBusError.new_for_dbus_error(
            "org.freedesktop.DBus.Error.NameHasNoOwner", "missing"
        )
        with patch.object(gio, "bus_get_sync") as bus:
            call = bus.return_value.call_sync
            call.side_effect = [
                no_owner,
                variant("(u)", (1,)),
                variant("(s)", (":1.13",)),
                variant("(v)", (variant("i", 2),)),
            ]
            backend = mouse_control.Backend(mouse_control.RATBAG, True)
            self.assertEqual(
                backend.get(mouse_control.MANAGER, "Manager", "APIVersion"), 2
            )
            self.assertEqual(
                [c.args[3] for c in call.call_args_list],
                ["GetNameOwner", "StartServiceByName", "GetNameOwner", "Get"],
            )
            self.assertEqual(call.call_args.args[0], ":1.13")
            self.assertEqual(call.call_args.args[6], gio.DBusCallFlags.NO_AUTO_START)
            call.reset_mock()
            call.side_effect = no_owner
            with self.assertRaises(mouse_control.GLib.Error):
                mouse_control.Backend(mouse_control.RATBAG, False)
            self.assertEqual(call.call_count, 1)


class MouseControlTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.path = root / "preferences.json"
        self.enterContext(
            patch.dict(os.environ, MOUSE_CONTROL_STATE_PATH=str(self.path))
        )
        self.enterContext(patch.object(mouse_control, "HID", root))
        self.real_wired = mouse_control.logitech_wired_connected
        self.wired = self.enterContext(
            patch.object(mouse_control, "logitech_wired_connected", return_value=False)
        )
        self.backend = self.enterContext(patch.object(mouse_control, "Backend"))
        self.service = self.backend.return_value
        self.service.owner = ":1.223"
        self.manager = mouse_control.MANAGER
        self.mouse = self.manager + "/device/hidraw10"
        self.profile = self.manager + "/profile/hidraw10/p0"
        self.stage = self.manager + "/resolution/hidraw10/p0/r1"
        self.other = self.manager + "/device/hidraw9"
        self.props = {
            (self.manager, "Manager", "APIVersion"): 2,
            (self.manager, "Manager", "Devices"): [self.other, self.mouse],
            (self.mouse, "Device", "Model"): "usb:046d:4093:0",
            (self.mouse, "Device", "Profiles"): [self.profile, self.profile + "1"],
            (self.profile, "Profile", "Disabled"): False,
            (self.profile, "Profile", "IsDirty"): False,
            (self.profile + "1", "Profile", "IsDirty"): False,
            (self.profile, "Profile", "Resolutions"): [self.stage],
            (self.stage, "Resolution", "IsActive"): True,
            (self.stage, "Resolution", "IsDisabled"): False,
            (self.stage, "Resolution", "Resolution"): 1000,
            (self.stage, "Resolution", "Resolutions"): [600, 800, 1000, 1200, 1600],
        }
        self.service.get.side_effect = lambda *key: self.props[key]
        self.naga = {
            "status": "available",
            "transport": "hyperspeed",
            "generation": 4,
            "observed": {"dpi": [1800, 1800], "battery_percent": 48, "charging": False},
        }

    def attach(self, product="4093", suffix="000B", node="hidraw10"):
        hid = mouse_control.HID / f"0003:046D:{product}.{suffix}"
        (hid / "hidraw" / node).mkdir(parents=True)
        return hid

    def test_naga_snapshot_maps_only_observed_status(self):
        self.service.call.return_value = json.dumps(self.naga)
        device = mouse_control.naga_status(1600)
        self.assertEqual(device["dpi"], 1800)
        self.assertEqual(device["battery"], 48)
        self.assertIs(device["charging"], False)
        self.assertEqual(device["preferred_dpi"], 1600)
        self.assertTrue(device["dpi_write"])
        self.assertEqual(device["target"], ":1.223/hyperspeed/4")
        self.service.call.assert_called_once_with(
            mouse_control.NAGA_PATH, mouse_control.NAGA_BUS, "GetSnapshot"
        )

    def test_logitech_battery_remains_real_when_dpi_backend_is_missing(self):
        supply = self.attach() / "power_supply/hidpp_battery_0"
        supply.mkdir(parents=True)
        (supply / "capacity").write_text("60")
        self.backend.side_effect = mouse_control.GLib.Error("unavailable")
        device = mouse_control.logitech_status()
        self.assertEqual(device["battery"], 60)
        self.assertIsNone(device["charging"])
        self.assertIsNone(device["dpi"])
        self.assertFalse(device["dpi_write"])
        self.assertIn("libratbag", device["error"])
        self.backend.side_effect = None
        self.assertEqual(mouse_control.logitech_status()["dpi"], 1000)
        (supply / "online").write_text("0")
        self.assertFalse(mouse_control.logitech_status()["connected"])
        self.service.call.assert_not_called()

    def test_packaged_ratbag_device_exposes_wired_logitech_dpi(self):
        self.attach()
        self.attach("C094", "000D", "hidraw7")
        self.attach("C094", "000C")
        self.wired.return_value = True
        self.assertFalse(mouse_control.logitech_status()["dpi_write"])
        self.props[self.mouse, "Device", "Model"] = "usb:046d:c094:0"
        self.props[self.stage, "Resolution", "Resolution"] = 1600
        device = mouse_control.logitech_status()
        self.assertEqual(device["dpi"], 1600)
        self.assertTrue(device["dpi_write"])
        self.assertEqual(device["connection"], "wired")
        self.assertIsNone(device["error"])
        self.assertIn("C094.000C", device["target"])

    def test_wired_usb_identity_takes_precedence_over_receiver_telemetry(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            usb_devices = Path(directory)
            receiver = usb_devices / "1-2"
            receiver.mkdir()
            (receiver / "idVendor").write_text("046d\n", encoding="utf-8")
            (receiver / "idProduct").write_text("c547\n", encoding="utf-8")
            wired = usb_devices / "1-8"
            wired.mkdir()
            (wired / "idVendor").write_text("046d\n", encoding="utf-8")
            (wired / "idProduct").write_text("c094\n", encoding="utf-8")

            self.assertTrue(self.real_wired(usb_devices))

    def test_discovery_after_start_and_reconnect_without_battery(self):
        self.assertFalse(mouse_control.logitech_status()["connected"])
        hid = self.attach()
        self.props[self.manager, "Manager", "Devices"] = []
        device = mouse_control.logitech_status()
        self.assertEqual(device["connection"], "lightspeed")
        self.assertFalse(device["dpi_write"])
        self.assertIn("libratbag", device["error"])
        self.props[self.manager, "Manager", "Devices"] = [self.mouse]
        old = mouse_control.logitech_status()
        self.assertEqual(old["dpi"], 1000)
        self.assertIsNone(old["battery"])
        hid.rename(hid.with_suffix(".002F"))
        self.assertNotEqual(mouse_control.logitech_status()["target"], old["target"])
        with self.assertRaises(mouse_control.MouseControlError):
            mouse_control.set_dpi("logitech", "1200", old["target"])
        self.service.call.assert_not_called()

    def test_explicit_naga_dpi_write_persists_only_after_verification(self):
        self.service.call.return_value = json.dumps(self.naga)
        with patch.object(mouse_control, "status_document", return_value={"schema": 1}):
            result = mouse_control.set_dpi("naga", "1800", ":1.223/hyperspeed/4")
        self.assertEqual(result, {"schema": 1})
        self.service.call.assert_called_with(
            mouse_control.NAGA_PATH,
            mouse_control.NAGA_BUS,
            "SetDpi",
            "(qq)",
            1800,
            1800,
        )
        self.service.get.assert_not_called()
        saved = json.loads(self.path.read_text())
        self.assertEqual(saved["preferred_dpi"], {"naga": 1800})
        self.assertEqual(saved["selected"], "naga")

    def test_naga_disappearance_and_owner_change(self):
        target = ":1.223/hyperspeed/4"
        self.service.call.return_value = json.dumps(self.naga)
        self.service.owner = ":1.224"
        with self.assertRaises(mouse_control.MouseControlError):
            mouse_control.set_dpi("naga", "1800", target)
        self.assertEqual(self.service.call.call_count, 1)
        self.service.owner = ":1.223"
        self.service.call.side_effect = [
            json.dumps(self.naga),
            json.dumps(dict(self.naga, generation=5)),
        ]
        with self.assertRaises(mouse_control.MouseControlError):
            mouse_control.set_dpi("naga", "1800", target)
        self.assertFalse(self.path.exists())
        self.service.get.assert_not_called()

    def stage_write(self, path, interface, method, *args):
        if method == "Set":
            self.assertEqual((path, interface), (self.stage, mouse_control.PROPERTIES))
            self.assertEqual(
                args[:3], ("(ssv)", mouse_control.RATBAG + ".Resolution", "Resolution")
            )
            self.assertEqual(args[-1].get_type_string(), "v")
            if self.props[self.stage, "Resolution", "Resolution"] != args[-1].unpack():
                self.props[self.profile, "Profile", "IsDirty"] = True
                self.props[self.stage, "Resolution", "Resolution"] = args[-1].unpack()
        else:
            self.assertEqual(
                (path, interface, method),
                (self.mouse, mouse_control.RATBAG + ".Device", "Commit"),
            )
            self.props[self.profile, "Profile", "IsDirty"] = False
            return 0

    def test_commit_reply_with_pending_change_is_unconfirmed(self):
        self.attach()
        target = mouse_control.logitech_status()["target"]

        def pending(*args):
            if args[2] == "Commit":
                return 0
            return self.stage_write(*args)

        self.service.call.side_effect = pending
        with self.assertRaisesRegex(mouse_control.MouseControlError, "Pending"):
            mouse_control.set_dpi("logitech", "1200", target)
        self.assertEqual(self.service.call.call_count, 2)
        self.assertEqual(self.props[self.stage, "Resolution", "Resolution"], 1200)
        self.assertFalse(mouse_control.logitech_status()["dpi_write"])
        self.assertFalse(self.path.exists())

    def test_two_wireless_mice_do_not_mix_controls_and_battery(self):
        self.attach()
        target = mouse_control.logitech_status()["target"]
        supply = (
            self.attach(suffix="000C", node="hidraw11") / "power_supply/hidpp_battery_1"
        )
        supply.mkdir(parents=True)
        (supply / "capacity").write_text("9")
        device = mouse_control.logitech_status()
        self.assertIsNone(device["battery"])
        self.assertFalse(device["dpi_write"])
        self.assertIn("Multiple wireless", device["error"])
        with self.assertRaises(mouse_control.MouseControlError):
            mouse_control.set_dpi("logitech", "1200", target)
        self.service.call.assert_not_called()
        (supply / "online").write_text("0")
        self.assertEqual(mouse_control.logitech_status()["target"], target)

    def test_two_wired_mice_block_control_even_if_only_one_managed(self):
        usb = self.path.parent / "usb"
        self.wired.side_effect = lambda: self.real_wired(usb)
        self.attach("C094")
        self.attach("C094", "000C", "hidraw11")
        self.props[self.mouse, "Device", "Model"] = "usb:046d:c094:0"
        for port in ("1-8", "1-9"):
            device = usb / port
            device.mkdir(parents=True)
            (device / "idVendor").write_text("046d")
            (device / "idProduct").write_text("c094")
            if port == "1-8":
                target = mouse_control.logitech_status()["target"]
        status = mouse_control.logitech_status()
        self.assertFalse(status["dpi_write"])
        self.assertIn("Multiple wired", status["error"])
        with self.assertRaises(mouse_control.MouseControlError):
            mouse_control.set_dpi("logitech", "1200", target)
        self.service.call.assert_not_called()

    def test_logitech_write_targets_only_the_selected_ratbag_device(self):
        self.attach()
        self.service.call.side_effect = self.stage_write
        target = mouse_control.logitech_status()["target"]
        with patch.object(mouse_control, "status_document"):
            mouse_control.set_dpi("logitech", "1200", target)
        self.assertEqual(self.service.call.call_count, 2)
        self.assertEqual(self.props[self.stage, "Resolution", "Resolution"], 1200)
        saved = json.loads(self.path.read_text())
        self.assertEqual(saved["preferred_dpi"], {"logitech": 1200})
        self.assertEqual(saved["selected"], "logitech")

    def test_commit_failure_never_saves_or_retries(self):
        self.attach()
        target = mouse_control.logitech_status()["target"]

        def fail(*args):
            if args[2] == "Commit":
                raise mouse_control.GLib.Error("lost")
            return self.stage_write(*args)

        self.service.call.side_effect = fail
        with self.assertRaises(mouse_control.GLib.Error):
            mouse_control.set_dpi("logitech", "1200", target)
        self.assertEqual(self.service.call.call_count, 2)
        self.assertFalse(self.path.exists())

    def test_switching_does_not_write_and_backend_failure_stays_local(self):
        self.attach()
        self.service.call.side_effect = mouse_control.GLib.Error("Naga missing")
        for vendor in ("naga", "logitech"):
            mouse_control.select_device(vendor)
            doc = mouse_control.status_document()
            self.assertEqual(doc["selected"], vendor)
            self.assertFalse(doc["devices"][0]["dpi_write"])
            self.assertEqual(doc["devices"][1]["dpi"], 1000)
        self.assertEqual(
            [c.args[2] for c in self.service.call.call_args_list],
            ["GetSnapshot", "GetSnapshot"],
        )
        self.assertEqual(json.loads(self.path.read_text())["preferred_dpi"], {})

    def test_not_committed_after_disappearance(self):
        self.attach()
        target = mouse_control.logitech_status()["target"]

        def remove(*args):
            self.stage_write(*args)
            self.props[self.manager, "Manager", "Devices"] = [self.other]

        self.service.call.side_effect = remove
        with self.assertRaises(mouse_control.MouseControlError):
            mouse_control.set_dpi("logitech", "1200", target)
        self.assertEqual(self.service.call.call_count, 1)
        self.assertFalse(self.path.exists())

    def test_ambiguous_unsupported_dirty_and_stale_requests_never_stage(self):
        self.attach()
        target = mouse_control.logitech_status()["target"]
        for key, val in [
            ((self.stage, "Resolution", "Resolutions"), [600]),
            ((self.stage, "Resolution", "Resolution"), (800, 1600)),
            ((self.profile + "1", "Profile", "IsDirty"), True),
            ((self.profile, "Profile", "Disabled"), True),
            ((self.stage, "Resolution", "IsActive"), False),
            ((self.manager, "Manager", "APIVersion"), 3),
            ((self.manager, "Manager", "Devices"), [self.mouse, self.mouse]),
        ]:
            with (
                patch.dict(self.props, {key: val}),
                self.assertRaises(mouse_control.MouseControlError),
            ):
                mouse_control.set_dpi("logitech", "1200", target)
        self.service.owner = ":1.444"
        with self.assertRaises(mouse_control.MouseControlError):
            mouse_control.set_dpi("logitech", "1200", target)
        self.service.call.assert_not_called()
        self.assertFalse(self.path.exists())

    def test_invalid_dpi_never_calls_a_backend(self):
        with self.assertRaisesRegex(
            mouse_control.MouseControlError, "from 100 through 50000"
        ):
            mouse_control.set_dpi("naga", "99")
        with self.assertRaises(mouse_control.MouseControlError):
            mouse_control.set_dpi("logitech", "1000")
        self.backend.assert_not_called()

    def test_warning_is_sent_once_at_fifteen_percent(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "preferences.json"
            with (
                patch.dict(os.environ, {"MOUSE_CONTROL_STATE_PATH": str(path)}),
                patch.object(
                    mouse_control, "send_battery_notification", return_value=True
                ) as send,
            ):
                preferences = mouse_control.default_preferences()
                mouse_control.evaluate_battery_notifications(
                    [battery_device("naga", 15)], preferences
                )
                mouse_control.evaluate_battery_notifications(
                    [battery_device("naga", 15)], preferences
                )
                mouse_control.evaluate_battery_notifications(
                    [battery_device("naga", 9)], preferences
                )

            send.assert_called_once_with("Razer Naga V3 Pro", 15)
            saved = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(saved["notification_levels"], {"logitech": 0, "naga": 1})

    def test_notification_state_is_independent_for_each_mouse(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "preferences.json"
            with (
                patch.dict(os.environ, {"MOUSE_CONTROL_STATE_PATH": str(path)}),
                patch.object(
                    mouse_control, "send_battery_notification", return_value=True
                ) as send,
            ):
                preferences = mouse_control.default_preferences()
                mouse_control.evaluate_battery_notifications(
                    [battery_device("naga", 15), battery_device("logitech", 15)],
                    preferences,
                )

            self.assertEqual(send.call_count, 2)
            saved = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(saved["notification_levels"], {"logitech": 1, "naga": 1})

    def test_charging_and_unavailable_batteries_do_not_notify(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "preferences.json"
            with (
                patch.dict(os.environ, {"MOUSE_CONTROL_STATE_PATH": str(path)}),
                patch.object(mouse_control, "send_battery_notification") as send,
            ):
                preferences = mouse_control.default_preferences()
                mouse_control.evaluate_battery_notifications(
                    [
                        battery_device("naga", 8, charging=True),
                        battery_device("logitech", None),
                    ],
                    preferences,
                )

            send.assert_not_called()
            self.assertFalse(path.exists())

    def test_recovery_above_warning_margin_rearms_notification(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "preferences.json"
            with (
                patch.dict(os.environ, {"MOUSE_CONTROL_STATE_PATH": str(path)}),
                patch.object(
                    mouse_control, "send_battery_notification", return_value=True
                ) as send,
            ):
                preferences = mouse_control.default_preferences()
                mouse_control.evaluate_battery_notifications(
                    [battery_device("naga", 15)], preferences
                )
                mouse_control.evaluate_battery_notifications(
                    [battery_device("naga", 20, charging=True)], preferences
                )
                mouse_control.evaluate_battery_notifications(
                    [battery_device("naga", 15)], preferences
                )

            self.assertEqual(send.call_count, 2)

    def test_notification_uses_omarchy_swaync_path_and_cable_reminder(self) -> None:
        with patch.object(mouse_control, "run", return_value="") as run:
            sent = mouse_control.send_battery_notification(
                "Logitech PRO X Superlight", 15
            )

        self.assertTrue(sent)
        arguments = run.call_args.args[0]
        self.assertEqual(arguments[0], "omarchy-notification-send")
        self.assertIn("normal", arguments)
        self.assertIn("Logitech PRO X Superlight battery low", arguments)
        self.assertIn(
            "Logitech PRO X Superlight is at 15%. Connect the USB charging cable.",
            arguments,
        )

    def test_legacy_twenty_percent_default_migrates_to_fifteen(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "preferences.json"
            path.write_text(
                json.dumps(
                    {
                        "schema": 1,
                        "selected": "logitech",
                        "preferred_dpi": {"naga": 1800},
                        "warning_threshold": 20,
                        "notification_levels": {"naga": 2, "logitech": 1},
                    }
                ),
                encoding="utf-8",
            )

            preferences = mouse_control.load_preferences(path)

            self.assertEqual(preferences["schema"], 2)
            self.assertEqual(preferences["selected"], "logitech")
            self.assertEqual(preferences["preferred_dpi"], {"naga": 1800})
            self.assertEqual(preferences["warning_threshold"], 15)
            self.assertEqual(
                preferences["notification_levels"], {"naga": 0, "logitech": 0}
            )
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), preferences)

    def test_warning_threshold_setting_persists_and_rearms_both_mice(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "preferences.json"
            preferences = mouse_control.default_preferences()
            preferences["notification_levels"] = {"naga": 1, "logitech": 1}
            mouse_control.save_preferences(preferences, path)
            with patch.dict(os.environ, {"MOUSE_CONTROL_STATE_PATH": str(path)}):
                mouse_control.set_warning_threshold("25")

            saved = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(saved["warning_threshold"], 25)
            self.assertEqual(saved["notification_levels"], {"logitech": 0, "naga": 0})

            with self.assertRaisesRegex(
                mouse_control.MouseControlError, "from 1 through 50"
            ):
                mouse_control.set_warning_threshold("0")


if __name__ == "__main__":
    unittest.main()
