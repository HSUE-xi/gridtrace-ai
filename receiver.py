import os
import logging
import paho.mqtt.client as mqtt
from models import EVENT, HEART


def receiver(store):
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="gridtrace-core-v1",
                         clean_session=False, manual_ack=True)
    if os.getenv("MQTT_USER"):
        client.username_pw_set(os.environ["MQTT_USER"], os.environ["MQTT_PASSWORD"])

    def connected(client, userdata, flags, code, properties):
        if not code.is_failure:
            client.subscribe([(EVENT, 1), (HEART, 1)])

    def message(client, userdata, msg):
        try:
            store.ingest(msg.topic, msg.payload)
        except Exception:
            logging.error("Ingestion unavailable. No ACK. Restart receiver after recovery.")
            client.disconnect()
            return
        if msg.qos:
            client.ack(msg.mid, msg.qos)

    client.on_connect = connected
    client.on_message = message
    client.connect_async(os.getenv("MQTT_HOST", "127.0.0.1"), int(os.environ["MQTT_PORT"]))
    client.loop_start()
    return client
