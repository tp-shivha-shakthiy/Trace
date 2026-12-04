"""Load test for the profile endpoint, using the seeded demo profile.

docker compose -f benchmarks/docker-compose.yml up -d --build --wait
locust -f benchmarks/locustfile.py --headless -u 50 -r 50 -t 60s \
    --reset-stats --host http://127.0.0.1:18000

Each user sends its next request as soon as the previous one returns, so
``-u 50`` means 50 requests in flight at all times.
"""

from locust import FastHttpUser, constant, task


class ProfileReader(FastHttpUser):
    wait_time = constant(0)

    @task
    def profile(self) -> None:
        self.client.get("/api/v1/developers/demo.developer")
