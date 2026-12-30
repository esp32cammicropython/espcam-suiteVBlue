"""
Home Assistant MQTT Discovery publisher.

Publishes retained discovery configuration messages so Home Assistant
auto-creates entities for this device:

- a camera entity fed by the raw JPEG image topic (image_topic),
- a binary_sensor for motion events (state_topic <prefix>/motion_state),
- generic sensors (battery percentage, distance, ...).

Discovery messages are published with retain=True so HA picks them up even
when it was offline during device boot. The discovery prefix defaults to
"homeassistant" and can be overridden per call.

Copyright (C) 2026 ESP32-CAM Suite Contributors
License: GPL-3.0-or-later
"""

import json
from .log import get_logger

log = get_logger("ha_discovery")


class HADiscovery:
    """Publish Home Assistant MQTT discovery configs for this device."""

    def __init__(self, mqtt, cfg, discovery_prefix="homeassistant"):
        self.mqtt = mqtt
        self.cfg = cfg
        self.prefix = discovery_prefix or "homeassistant"

        # Node id: derived from the topic prefix, made HA-safe
        node = cfg.get("mqtt.topic_prefix", "esp32cam") if cfg else "esp32cam"
        node = node or "esp32cam"
        self.node_id = "".join(
            ch if ch.isalnum() or ch == "_" else "_" for ch in node)

        self._device = {
            "identifiers": ["esp32cam_" + self.node_id],
            "name": "ESP32-CAM " + self.node_id,
            "manufacturer": "ESP32-CAM Suite Contributors",
            "model": "AI-Thinker ESP32-CAM",
            "sw_version": "1.1.0",
        }

    def _publish(self, component, object_id, payload):
        topic = "%s/%s/%s/%s/config" % (self.prefix, component,
                                        self.node_id, object_id)
        ok = self.mqtt.publish(topic, json.dumps(payload).encode("utf-8"),
                               retain=True)
        if ok:
            log.info("HA discovery published: %s/%s", component, object_id)
        else:
            log.error("HA discovery publish failed: %s/%s",
                      component, object_id)
        return ok

    def publish_camera_discovery(self):
        """Camera entity fed by the raw JPEG topic <prefix>/image."""
        payload = {
            "name": "ESP32-CAM Snapshot",
            "unique_id": self.node_id + "_camera",
            "image_topic": "%s/image" % self.mqtt.prefix,
            "device": self._device,
        }
        return self._publish("camera", "camera", payload)

    def publish_binary_sensor_discovery(self, name="Motion",
                                        state_suffix="motion_state"):
        """Binary sensor driven by ON/OFF payloads on <prefix>/<suffix>."""
        payload = {
            "name": name,
            "unique_id": self.node_id + "_" + state_suffix,
            "state_topic": "%s/%s" % (self.mqtt.prefix, state_suffix),
            "payload_on": "ON",
            "payload_off": "OFF",
            "device_class": "motion",
            "device": self._device,
        }
        return self._publish("binary_sensor", state_suffix, payload)

    def publish_sensor_discovery(self, name, state_suffix, unit=None,
                                 device_class=None):
        """Generic numeric/text sensor on <prefix>/<suffix>."""
        payload = {
            "name": name,
            "unique_id": self.node_id + "_" + state_suffix,
            "state_topic": "%s/%s" % (self.mqtt.prefix, state_suffix),
            "device": self._device,
        }
        if unit:
            payload["unit_of_measurement"] = unit
        if device_class:
            payload["device_class"] = device_class
        return self._publish("sensor", state_suffix, payload)

    def publish_battery_discovery(self):
        """Battery percentage sensor on <prefix>/battery."""
        return self.publish_sensor_discovery(
            "Battery", "battery", unit="%", device_class="battery")
