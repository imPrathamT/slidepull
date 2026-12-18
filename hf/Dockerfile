# Hugging Face Space for SlidePull: builds the latest code from GitHub and serves it publicly on :7860.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 \
    SLIDEPULL_CLOUD=1 SLIDEPULL_PUBLIC=1 SLIDEPULL_NO_BROWSER=1 SLIDEPULL_WORKERS=2 \
    HOME=/home/user SLIDEPULL_DATA_DIR=/home/user/data

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg git \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --uid 1000 user

# Change this line (or use "Factory rebuild") to pull the newest code.
ARG SLIDEPULL_REF=main
RUN git clone --depth 1 --branch ${SLIDEPULL_REF} https://github.com/imPrathamT/slidepull /opt/slidepull \
    && pip install /opt/slidepull

USER user
WORKDIR /home/user
RUN mkdir -p /home/user/data
EXPOSE 7860
CMD ["slidepull", "serve", "--host", "0.0.0.0", "--port", "7860", "--data-dir", "/home/user/data"]
