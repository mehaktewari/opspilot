# syntax=docker/dockerfile:1
# OpsPilot: the web app, the agent, the safety policy and the runbooks in one image.
#
#   docker build -f dashboard/Dockerfile -t opspilot .        (from the repository root)
#   docker run -p 8080:8080 -v opspilot-data:/data opspilot
#
# Everything OpsPilot writes goes to /data: the database, the key that encrypts the GitHub token,
# and its clones of your repositories. Settings come from environment variables (see .env.example);
# no .env file is ever copied into the image.
ARG PYTHON=3.14-slim

FROM python:${PYTHON} AS build
WORKDIR /src
COPY agent/ agent/
COPY dashboard/requirements.txt dashboard/requirements.txt
RUN python -m venv /venv \
 && /venv/bin/pip install --no-cache-dir ./agent -r dashboard/requirements.txt

FROM python:${PYTHON}
# git: OpsPilot reverts bad commits with it. tini: passes stop signals on and cleans up git's child processes.
RUN apt-get update \
 && apt-get install -y --no-install-recommends git tini \
 && rm -rf /var/lib/apt/lists/* \
 && useradd --uid 10001 --create-home --home-dir /home/opspilot opspilot \
 && mkdir /data && chown 10001:10001 /data
COPY --from=build /venv /venv
WORKDIR /app
COPY dashboard/app dashboard/app
COPY dashboard/create_admin.py dashboard/demo_sandbox.py dashboard/send_test_alert.py dashboard/
COPY agent/scenarios agent/scenarios
COPY policies/execute.rego policies/execute.rego
COPY docs/runbooks docs/runbooks
ENV PATH=/venv/bin:$PATH \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DASHBOARD_DB=/data/opspilot.db \
    OPSPILOT_WORKDIR=/data/repos
USER 10001:10001
VOLUME /data
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD ["python", "-c", "import sys, urllib.request; sys.exit(urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=4).status != 200)"]
ENTRYPOINT ["tini", "--"]
# --proxy-headers: behind an ingress, set FORWARDED_ALLOW_IPS to the proxy's address so sign-in
# throttling sees the real client address (only trusted proxies may set it).
CMD ["uvicorn", "--app-dir", "dashboard", "app.main:app", "--host", "0.0.0.0", "--port", "8080", "--proxy-headers"]
