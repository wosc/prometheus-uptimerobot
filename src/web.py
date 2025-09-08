"""UptimeRobot Prometheus Exporter.

A Flask application that exports UptimeRobot monitor metrics in Prometheus format.
"""

import argparse
import logging
import os
import time
import traceback
from configparser import ConfigParser
from datetime import datetime
from typing import Any, Dict, List, Optional, Union

import requests
from flask import Flask, Response
from prometheus_client import core, generate_latest, CollectorRegistry

# Constants
API_BASE_URL = "https://api.uptimerobot.com/v3"
DEFAULT_HOST = "0.0.0.0"
DEFAULT_PORT = 9429
LOG_FORMAT = "%(asctime)s %(levelname)-5.5s [%(name)s] %(message)s"
NAMESPACE = "uptimerobot"
MIMETYPE_TEXT_PLAIN = "text/plain"

# Configure logging
logging.basicConfig(level=logging.INFO, format=LOG_FORMAT)
logger = logging.getLogger(__name__)

app = Flask(__name__)


class PrometheusGauge(core.GaugeMetricFamily):
    """Custom Gauge metric family with namespace support."""
    
    def __init__(self, name: str, documentation: str, namespace: str = NAMESPACE) -> None:
        """Initialize a new gauge metric.
        
        Args:
            name: The metric name (without namespace)
            documentation: Description of the metric
            namespace: Metric namespace (default: uptimerobot)
        """
        super().__init__(f"{namespace}_{name}", documentation)
        self._name = name

    def __call__(self, value: Union[int, float], labels: Optional[Dict[str, str]] = None) -> None:
        """Add a sample to the metric.
        
        Args:
            value: The metric value
            labels: Optional labels for the metric
        """
        if labels is None:
            labels = {}
        self.samples.append(core.Sample(self.name, labels, value))

    def clone(self) -> 'PrometheusGauge':
        """Create a clone of this gauge."""
        return type(self)(self._name, self.documentation)


class UptimeRobotCollector:
    """Prometheus collector for UptimeRobot metrics."""
    
    STATUS_UP = "UP"
    STATUS_PAUSED = "PAUSED"

    def __init__(self, api_key: str) -> None:
        """Initialize the collector.
        
        Args:
            api_key: UptimeRobot API key
            
        Raises:
            ValueError: If API key is empty
            TypeError: If API key is not a string
        """
        if not api_key:
            raise ValueError("API key is required")
        if not isinstance(api_key, str):
            raise TypeError("API key must be a string")
        self.api_key = api_key

    @staticmethod
    def _parse_iso_datetime(iso_string: str) -> Optional[float]:
        """Convert ISO datetime string to Unix timestamp.
        
        Args:
            iso_string: ISO 8601 formatted datetime string
            
        Returns:
            Unix timestamp or None if parsing fails
        """
        try:
            # Parse ISO 8601 format: 2025-11-28T21:31:54.000Z
            dt = datetime.fromisoformat(iso_string.replace('Z', '+00:00'))
            return dt.timestamp()
        except (ValueError, AttributeError) as e:
            logger.error(f"Failed to parse datetime '{iso_string}': {e}")
            return None

    @classmethod
    def configure(cls, api_key: str) -> 'UptimeRobotCollector':
        """Factory method to create a configured collector.
        
        Args:
            api_key: UptimeRobot API key
            
        Returns:
            Configured UptimeRobotCollector instance
        """
        return cls(api_key)

    @property
    def metrics(self) -> Dict[str, PrometheusGauge]:
        """Define available metrics."""
        return {
            "up": PrometheusGauge("up", "Is the monitor up?"),
            "status": PrometheusGauge("status", "Numeric status of the monitor"),
            "responsetime": PrometheusGauge("responsetime", "Most recent monitor responsetime"),
            "ssl_expire": PrometheusGauge("ssl_expire", "Date of cert expiration"),
            "scrape_duration_seconds": PrometheusGauge(
                "scrape_duration_seconds", "Duration of uptimerobot.com scrape"
            ),
        }

    def describe(self) -> List[PrometheusGauge]:
        """Return metric descriptions."""
        return list(self.metrics.values())

    def collect(self) -> List[PrometheusGauge]:
        """Collect metrics from UptimeRobot API.
        
        Returns:
            List of metric families with current values
            
        Raises:
            Exception: If data collection fails
        """
        try:
            start_time = time.time()
            metrics = {key: value.clone() for key, value in self.metrics.items()}
            
            monitors = self._get_monitors()
            for monitor in monitors:
                self._process_monitor(monitor, metrics)

            # Add scrape duration metric
            scrape_duration = time.time() - start_time
            metrics["scrape_duration_seconds"](scrape_duration)

            return list(metrics.values())

        except Exception as e:
            logger.error(f"Error collecting data from UptimeRobot: {e}")
            raise

    def _process_monitor(self, monitor: Dict[str, Any], metrics: Dict[str, PrometheusGauge]) -> None:
        """Process a single monitor and update metrics.
        
        Args:
            monitor: Monitor data from API
            metrics: Dictionary of metric collectors
        """
        try:
            status = monitor.get("status")
            labels = {
                "monitor_name": monitor["friendlyName"],
                "monitor_type": monitor["type"],
                "monitor_url": monitor["url"],
                "monitor_paused": "true" if status == self.STATUS_PAUSED else "false",
            }

            # Set monitor up/down status
            metrics["up"](1 if status == self.STATUS_UP else 0, labels)
            
            # Set numeric status
            status_value = 1 if status == self.STATUS_UP else 0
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
            logger.error(f"Error processing monitor {monitor.get('friendlyName', 'unknown')}: {e}")

    def _get_monitors(self) -> List[Dict[str, Any]]:
        """Fetch all monitors from UptimeRobot API with pagination.
        
        Returns:
            List of monitor data dictionaries
        """
        monitors = []
        response = self._get_paginated()
        if response:
            monitors.extend(response.get("data", []))
            
            level = 0
            while "nextLink" in response and response.get("nextLink"):
                response = self._get_paginated(response["nextLink"])
                if response:
                    monitors.extend(response.get("data", []))
                    level += 1
                    logger.info(f"Fetched page {level} with {len(response.get('data', []))} monitors")
                else:
                    break
                    
        return monitors

    def _get_paginated(self, next_link: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """Fetch a page of monitors from the API.
        
        Args:
            next_link: URL for next page, if None uses base URL
            
        Returns:
            API response data or None if request fails
        """
        url = next_link if next_link else f"{API_BASE_URL}/monitors/"
        headers = {
            "accept": "application/json", 
            "authorization": f"Bearer {self.api_key}"
        }

        try:
            response = requests.get(url, headers=headers, timeout=30)
            response.raise_for_status()
            return response.json()
            
        except requests.RequestException as e:
            logger.error(f"Failed to fetch monitors from {url}: {e}")
            return None

@app.route("/metrics")
def metrics() -> Response:
    """Endpoint to serve Prometheus metrics.
    
    Returns:
        Response with metrics in Prometheus format or error message
    """
    try:
        api_key = app.config.get("UPTIMEROBOT_API_KEY")
        if not api_key:
            return Response(
                "# Error: UptimeRobot API key not configured\n", 
                mimetype=MIMETYPE_TEXT_PLAIN, 
                status=500
            )
            
        collector = UptimeRobotCollector.configure(api_key)
        
        registry = CollectorRegistry(auto_describe=True)
        registry.register(collector)
        data = generate_latest(registry)

        return Response(data, mimetype=MIMETYPE_TEXT_PLAIN)

    except Exception as e:
        logger.error(f"Error collecting metrics: {e}")
        trace = traceback.format_exc()
        return Response(
            f"# Error collecting metrics\n{trace}", 
            mimetype=MIMETYPE_TEXT_PLAIN, 
            status=500
        )


def parse_arguments() -> argparse.Namespace:
    """Parse command line arguments.
    
    Returns:
        Parsed command line arguments
    """
    parser = argparse.ArgumentParser(description="UptimeRobot Prometheus Exporter")
    parser.add_argument(
        "--host", 
        default=DEFAULT_HOST, 
        help=f"Bind host (default: {DEFAULT_HOST})"
    )
    parser.add_argument(
        "--port", 
        type=int, 
        default=DEFAULT_PORT, 
        help=f"Bind port (default: {DEFAULT_PORT})"
    )
    parser.add_argument(
        "--config", 
        help="Path to the configuration file"
    )
    return parser.parse_args()


def load_config(config_path: str) -> Optional[ConfigParser]:
    """Load configuration from file.
    
    Args:
        config_path: Path to the configuration file
        
    Returns:
        ConfigParser instance or None if loading fails
    """
    try:
        config = ConfigParser()
        config.read(os.path.expanduser(config_path))
        return config
    except Exception as e:
        logger.error(f"Failed to read configuration file: {e}")
        return None


def get_api_key(config: Optional[ConfigParser]) -> Optional[str]:
    """Get API key from environment or config file.
    
    Args:
        config: Optional ConfigParser instance
        
    Returns:
        API key string or None if not found
    """
    # Try environment variable first
    api_key = os.environ.get("UPTIMEROBOT_API_KEY")
    if api_key:
        return api_key
    
    # Try config file
    if config:
        try:
            return config.get("default", "api_key")
        except Exception:
            pass
    
    return None


def main() -> None:
    """Main entry point for the application."""
    options = parse_arguments()

    # Load configuration if specified
    config = None
    if options.config:
        config = load_config(options.config)

    # Get API key
    api_key = get_api_key(config)
    if not api_key:
        logger.error("UptimeRobot API key not found in environment or config file")
        return

    # Configure Flask app
    app.config["UPTIMEROBOT_API_KEY"] = api_key

    logger.info(f"Starting server on {options.host}:{options.port}")
    app.run(host=options.host, port=options.port)


if __name__ == "__main__":
    main()
