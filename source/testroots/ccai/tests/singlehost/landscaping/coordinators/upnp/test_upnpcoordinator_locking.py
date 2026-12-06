import threading
import unittest
from unittest.mock import MagicMock, patch

try:
    from ccai.landscaping.coordinators.upnp.upnpcoordinator import UpnpCoordinator
    from ccai.landscaping.landscapeparameters import LandscapeActivationParams
    from ccai.interop.protocols.upnp.model.description.deviceevidence import DeviceEvidence
    from ccai.interop.protocols.upnp.model.upnpdevicedetail import UpnpDeviceDetail
except ImportError:
    UpnpCoordinator = None

MODULE = 'ccai.landscaping.coordinators.upnp.upnpcoordinator'


def _detail(usn, ip, location):
    evidence = DeviceEvidence(
        usn=usn,
        status="ssdp:alive",
        server="server",
        location=location,
        ip=ip,
        other={},
        presence=MagicMock()
    )
    return UpnpDeviceDetail(None, evidence)


class TestUpnpCoordinatorLocking(unittest.TestCase):

    def setUp(self):
        if UpnpCoordinator is None:
            self.skipTest("UpnpCoordinator not available")

        # The coordinator reads the excluded interfaces from the application context in activate()
        app_patch = patch(MODULE + '.ThisApplicationSingleton')
        app_singleton = app_patch.start()
        app_singleton.return_value.context.lookup.return_value = None
        self.addCleanup(app_patch.stop)

        # A plain MagicMock is used for the landscape, it must stay alive (the coordinator keeps a weak reference)
        self.lscape = MagicMock()
        self.lscape.layer_configuration.landscape_info = {}

    def _create_coordinator(self, presence=None):
        with patch(MODULE + '.UpnpDeviceFactory'):
            coordinator = UpnpCoordinator(self.lscape, presence=MagicMock() if presence is None else presence)
        return coordinator

    def test_refresh_description_called_without_lock(self):
        # Approved rewrite (D41/D42): the extension is attached in establish_connectivity by _attach_extension,
        # the device description is loaded and refreshed without holding the coordinator lock.
        coordinator = self._create_coordinator()

        _, device = coordinator.create_landscape_device(self.lscape, {"deviceType": "network/upnp", "name": "dev", "USN": "uuid:device-uuid"})

        location = "http://192.0.2.100:80/description.xml"
        detail = _detail("uuid:device-uuid::upnp:rootdevice", "192.0.2.100", location)

        lock_free_during = {}

        def lock_is_free():
            # The coordinator lock is an RLock, so it is checked from another thread
            result = {}

            def try_acquire():
                acquired = coordinator._coord_lock.acquire(blocking=False)
                if acquired:
                    coordinator._coord_lock.release()
                result["free"] = acquired

            checker = threading.Thread(target=try_acquire)
            checker.start()
            checker.join(5)
            return result.get("free", False)

        mock_extension = MagicMock()
        mock_extension.refresh_description.side_effect = lambda *args, **kwargs: lock_free_during.__setitem__("refresh", lock_is_free())

        def load_description(*args, **kwargs):
            lock_free_during["load"] = lock_is_free()
            return MagicMock()

        with patch(MODULE + '.device_description_load', side_effect=load_description), \
             patch(MODULE + '.device_description_find_components') as mock_find, \
             patch(MODULE + '.get_interface_for_ip', return_value=None), \
             patch.object(coordinator, '_create_root_device', return_value=mock_extension):

            mock_find.return_value = (MagicMock(), "http://base", "Mfg", "Model", "1.0", "Desc")

            coordinator._attach_extension(device, detail, {"USN": "uuid:device-uuid"})

        mock_extension.refresh_description.assert_called_once()
        self.assertTrue(lock_free_during["load"], "device_description_load was called with the coordinator lock held")
        self.assertTrue(lock_free_during["refresh"], "refresh_description was called with the coordinator lock held")
        self.assertIs(device.upnp, mock_extension)
        self.assertEqual(device.ipaddr, "192.0.2.100")

    def test_hint_consumes_first_matching_device(self):
        # Approved rewrite (D41/D42): matching is on the declared UDN only, _match_hints_to_discovered was removed.
        # A UDN that only starts with the declared UDN does not match, and the first reply for a UDN is kept.
        coordinator = self._create_coordinator()

        detail_prefix = _detail("uuid:one-extra::upnp:rootdevice", "192.0.2.9", "http://192.0.2.9/desc.xml")
        detail1 = _detail("uuid:ONE::upnp:rootdevice", "192.0.2.10", "http://192.0.2.10/desc.xml")
        detail2 = _detail("uuid:one", "192.0.2.11", "http://192.0.2.11/desc.xml")

        discovered = {
            detail_prefix.evidence.usn: detail_prefix,
            detail1.evidence.usn: detail1,
            detail2.evidence.usn: detail2,
        }

        matches = coordinator._match_discovered_by_udn(discovered)

        self.assertEqual(sorted(matches.keys()), ["one", "one-extra"])
        self.assertIs(matches["one"], detail1)
        self.assertIs(matches["one-extra"], detail_prefix)

    def test_startup_scan_matching_devices_keyed_by_usn(self):
        # Approved rewrite (D41/D42): startup_scan was replaced by establish_connectivity, which matches the
        # discovered devices to the declarations by UDN and records found / matched / missing devices.
        usn = "uuid:device-uuid::upnp:rootdevice"
        detail = _detail(usn, "192.0.2.20", "http://192.0.2.20/desc.xml")

        window = MagicMock()
        window.devices_found = {usn: detail}
        window.wait.return_value = True

        presence = MagicMock()
        presence.is_running = True
        presence.discover_devices.return_value = window

        coordinator = self._create_coordinator(presence=presence)
        coordinator.create_landscape_device(self.lscape, {"deviceType": "network/upnp", "name": "dev", "hint": "device-uuid"})

        attached = []

        def fake_attach(device, device_detail, configinfo):
            attached.append((device.udn, device_detail))
            with coordinator.begin_locked_coordinator_scope():
                coordinator._cl_matched_devices.append(device.udn)

        with patch.object(coordinator, "_attach_extension", side_effect=fake_attach):
            results = coordinator.establish_connectivity(LandscapeActivationParams())

        self.assertEqual(results, [("device-uuid", "192.0.2.20", True, None, None, None)])
        self.assertEqual(attached, [("device-uuid", detail)])
        self.assertIn("device-uuid", coordinator.found_devices)
        self.assertIn("device-uuid", coordinator.matched_devices)
        self.assertEqual(coordinator.missing_devices, [])
        presence.register_root_device_notification_handler.assert_called_once()


if __name__ == "__main__":
    unittest.main()
