"""Run inside the unmodified simulator image via stdin, for the alternate test input only."""
import os
import sys
from src.mqtt_publisher import BackendAuthClient, MqttQoS1Publisher, Rain002PublisherService, build_rain002_bundle
from scripts.run_rain002_publisher import fetch_simulator_context

rid = sys.argv[1]
ctx = fetch_simulator_context("http://normal:8003", rid)
assert ctx["water_m"] == 0.35 and not ctx["blocked_devices"]
bundle = build_rain002_bundle(run_id=rid)
water = bundle["events"][1]
water.update(event_type="WATER_READING", severity="LOW", measurements={"water_m": ctx["water_m"]})
mqtt = MqttQoS1Publisher(host=os.environ["MQTT_HOST"], port=1883, username=os.environ["MQTT_USER"],
                         password=os.environ["MQTT_PASSWORD"])
with BackendAuthClient(os.environ["GRIDTRACE_API_URL"]) as client:
    report = Rain002PublisherService(client, mqtt).run_once(
        username=os.environ["GRIDTRACE_SIM_USER"], password=os.environ["GRIDTRACE_SIM_PASSWORD"],
        bundle=bundle, context_payload=ctx)
    assert report["context_synced"] and report["logout_ok"] and report["events_published"] == 2
    assert report["register_response"]["supplemented"] == ["SW-04"]
    print(rid, "normal water published, snapshot synced")
