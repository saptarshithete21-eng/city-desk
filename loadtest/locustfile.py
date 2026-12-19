"""Load test: 50 people using the API at the same time for 2 minutes.

    docker compose --profile load run --rm locust

Ends with exit code 1 if any request fails or the P95 latency misses the target.
"""

import random

from locust import HttpUser, between, events, task

CITIES = ["nagpur", "mumbai", "pune", "delhi", "bengaluru"]
P95_TARGET_MS = 200


class Visitor(HttpUser):
    wait_time = between(0.1, 0.5)

    def ask(self, path: str) -> None:
        # `name` groups all five cities into one line of the report.
        self.client.get(path.format(city=random.choice(CITIES)), name=path)

    @task(4)
    def weather_last_week(self):
        self.ask("/weather/{city}")

    @task(3)
    def this_week_against_last_week(self):
        self.ask("/weather/{city}/compare")

    @task(3)
    def aqi_last_week(self):
        self.ask("/aqi/{city}")

    @task(4)
    def aqi_now(self):
        self.ask("/aqi/{city}/current")

    @task(1)
    def cities(self):
        self.ask("/cities")


@events.quitting.add_listener
def check_target(environment, **_):
    total = environment.stats.total
    p95 = total.get_response_time_percentile(0.95) or 0
    passed = total.num_requests > 0 and total.num_failures == 0 and p95 <= P95_TARGET_MS
    print(f"P95 {p95:.0f} ms (target {P95_TARGET_MS}), {total.num_failures} failures", end=" ")
    print("-> PASS" if passed else "-> FAIL")
    environment.process_exit_code = 0 if passed else 1
