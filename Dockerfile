FROM docker:cli AS dockercli

FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1

# postgresql-client provides pg_restore / psql for validating and drilling dumps
# mariadb-client provides mariadb client for drilling MariaDB dumps
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      ca-certificates postgresql-client mariadb-client \
 && rm -rf /var/lib/apt/lists/*

# docker cli to run throwaway postgres/mariadb servers
COPY --from=dockercli /usr/local/bin/docker /usr/local/bin/docker

COPY requirements.txt /requirements.txt
RUN python -m pip install --no-cache-dir -r /requirements.txt

WORKDIR /opt/ubverify
COPY ubverify.py ubnotify.py /opt/ubverify/
RUN touch /opt/ubverify/manifest.json
RUN chmod +x /opt/ubverify/ubverify.py /opt/ubverify/ubnotify.py

CMD ["python3", "/opt/ubverify/ubnotify.py"]
