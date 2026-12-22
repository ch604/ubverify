FROM python:3.15-alpine

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1

# postgresql-client provides pg_restore / psql for validating and drilling dumps
# mariadb-client provides mariadb client for drilling MariaDB dumps
RUN apk add --no-cache \
      ca-certificates \
      postgresql-client \
      mariadb-client \
      docker-cli \
      tzdata less procps-ng

COPY requirements.txt /requirements.txt
RUN python -m pip install --no-cache-dir -r /requirements.txt

WORKDIR /opt/ubverify
COPY ubcommon.py ubverify.py ubnotify.py /opt/ubverify/
RUN touch /opt/ubverify/manifest.json \
      && chmod +x /opt/ubverify/ubverify.py /opt/ubverify/ubnotify.py

CMD ["python3", "-u", "/opt/ubverify/ubnotify.py"]
