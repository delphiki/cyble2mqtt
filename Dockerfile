FROM python:3.12-slim AS app

RUN apt-get update \
 && apt-get install -y --no-install-recommends rtl-sdr \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY homerider.py lora.py hastats.py cyble2mqtt.py ./
COPY tools ./tools

ENV PYTHONUNBUFFERED=1 DATA_DIR=/data TZ=Europe/Paris
VOLUME /data
ENTRYPOINT ["python3", "/app/cyble2mqtt.py"]

# docker build --target test .  -> runs the tests on fictional frames
FROM app AS test
ARG FULL_TESTS=1
ENV FULL_TESTS=$FULL_TESTS
COPY tests ./tests
RUN python3 -m unittest discover -s tests -v

# default target: the application alone
FROM app
