from configparser import ConfigParser
import os
import argparse
import requests
import time
import traceback
from datetime import datetime
from prometheus_client import core, generate_latest
from flask import Flask, Response

# Import Flask logging
import logging

log = logging.getLogger("werkzeug")
LOG_FORMAT = "%(asctime)s %(levelname)-5.5s [%(name)s] %(message)s"

app = Flask(__name__)


class Gauge(core.GaugeMetricFamily):
    NAMESPACE = "uptimerobot"

    def __init__(self, name, documentation):
        super().__init__("%s_%s" % (self.NAMESPACE, name), documentation)
        self._name = name

    def __call__(self, value, labels=None):
        if labels is None:
            labels = {}
        self.samples.append(core.Sample(self.name, labels, value))

    def clone(self):
        return type(self)(self._name, self.documentation)


class UptimeRobotCollector:
    API_URL = "https://api.uptimerobot.com/v3"
    STATUS_UP = "UP"

    def __init__(self, api_key):
        if not api_key:
            raise ValueError("API key is required")
        if not isinstance(api_key, str):
            raise TypeError("API key must be a string")
        self.api_key = api_key

    @staticmethod
    def _parse_iso_datetime(iso_string):
        """Convert ISO datetime string to Unix timestamp"""
        try:
            # Parse ISO 8601 format: 2025-11-28T21:31:54.000Z
            dt = datetime.fromisoformat(iso_string.replace('Z', '+00:00'))
            return dt.timestamp()
        except (ValueError, AttributeError) as e:
            log.error(f"Failed to parse datetime '{iso_string}': {e}")
            return None

    @staticmethod
    def configure(api_key):
        return UptimeRobotCollector(api_key)

    METRICS = {
        "up": Gauge("up", "Is the monitor up?"),
        "status": Gauge("status", "Numeric status of the monitor"),
        "responsetime": Gauge("responsetime", "Most recent monitor responsetime"),
        "ssl_expire": Gauge("ssl_expire", "Date of cert expiration"),
        "scrape_duration_seconds": Gauge(
            "scrape_duration_seconds", "Duration of uptimerobot.com scrape"
        ),
    }

    def describe(self):
        return self.METRICS.values()

    def collect(self):
        try:
            start = time.time()
            metrics = {key: value.clone() for key, value in self.METRICS.items()}
            
            monitors = self._get_monitors()
            for monitor in monitors:
                try:
                    status = monitor.get("status")
                    labels = {
                        "monitor_name": monitor["friendlyName"],
                        "monitor_type": monitor["type"],
                        "monitor_url": monitor["url"],
                        "monitor_paused": "true" if status == "PAUSED" else "false",
                    }

                    # Set monitor up/down status
                    metrics["up"](1 if status == "UP" else 0, labels)
                    
                    # Set numeric status (you might need to map string status to numbers)
                    status_value = 1 if status == "UP" else 0
                    metrics["status"](status_value, labels)
                    
                    # Set response time if available
                    response_time = monitor.get("responseTime")
                    if response_time is not None:
                        metrics["responsetime"](response_time, labels)
                    
                    # Handle SSL expiry date
                    ssl_info = monitor.get("sslExpiryDateTime")
                    if ssl_info:
                        ssl_timestamp = self._parse_iso_datetime(ssl_info)
                        if ssl_timestamp is not None:
                            metrics["ssl_expire"](ssl_timestamp, labels)
                except Exception as e:
                    log.error(
                        f"Error processing monitor {monitor['friendlyName']}: {e}"
                    )

            # Adding scrape duration metric
            metrics["scrape_duration_seconds"](time.time() - start)

            return list(metrics.values())

        except Exception as e:
            log.error(f"Error collecting data from UptimeRobot: {e}")
            raise e

    def _get_monitors(self):
        result = []
        response = self._get_paginated()
        result.extend(response.get("data", ()))
        level = 0
        while "nextLink" in response and response.get("nextLink") is not None:
            response = self._get_paginated(response["nextLink"])
            result.extend(response.get("data", ()))
            level += 1
            print(f"Level {level} - {len(response.get('data', []))} pages of monitors fetched")
        return result

    def _get_paginated(self, nextlink=None):
        #time.sleep(20)
        if nextlink:
            url = nextlink
        else:
            url = f"{self.API_URL}/monitors/"
        
        headers = {"accept":"application/json", "authorization": "Bearer " + self.api_key}

        try:
            response = requests.get(    
                url,
                headers=headers
            )
            if response.status_code != 200:
                raise requests.HTTPError(f"HTTP {response.status_code}: {response.text}")
            return response.json()
            
        except Exception as e:
            print(str(e))
            return None

@app.route("/metrics")
def metrics():
    try:
        collector = UptimeRobotCollector.configure(
            api_key=app.config["UPTIMEROBOT_API_KEY"]
        )
        
        registry = core.CollectorRegistry(auto_describe=True)
        registry.register(collector)
        data = generate_latest(registry)

        return Response(data, mimetype="text/plain")

    except Exception as e:
        log.error(f"Error collecting metrics: {e}")
        trace = traceback.format_exc()
        return Response(f"# Error collecting metrics\n{trace}", mimetype="text/plain", status=500)
def main():
    parser = argparse.ArgumentParser(description="Uptime Robot Metrics Exporter")
    parser.add_argument(
        "--host", default="0.0.0.0", help="Bind host (default: 0.0.0.0)"
    )
    parser.add_argument(
        "--port", type=int, default=9429, help="Bind port (default: 9429)"
    )
    parser.add_argument(
        "--config", required=False, help="Path to the configuration file"
    )
    options = parser.parse_args()

    if options.config:
        try:
            config = ConfigParser()
            config.read(os.path.expanduser(options.config))
            get = lambda x: config.get("default", x)  # noqa
        except ConfigParser.Error as e:
            log.error(f"Failed to read configuration file: {str(e)}")

    api_key = os.environ.get("UPTIMEROBOT_API_KEY") or (
        get("api_key") if "config" in locals() else None
    )

    logging.basicConfig(level=logging.INFO, format=LOG_FORMAT)
    app.config["UPTIMEROBOT_API_KEY"] = api_key

    log.info(f"Starting server on {options.host}:{options.port}")
    app.run(host=options.host, port=options.port)


if __name__ == "__main__":
    main()
