# Build with the Zoom Meeting SDK for Linux unpacked into bot/lib/zoomsdk (not in the repo).
FROM ubuntu:24.04

SHELL ["/bin/bash", "-c"]
ARG DEBIAN_FRONTEND=noninteractive

RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential ca-certificates cmake curl git pkgconf tar unzip zip \
    libopencv-dev libdbus-1-3 dbus libgbm1 libgl1 libgl1-mesa-dri libglib2.0-0 libglib2.0-dev \
    libssl-dev libx11-dev libx11-xcb1 libxcb-image0 libxcb-keysyms1 libxcb-randr0 \
    libxcb-shape0 libxcb-shm0 libxcb-xfixes0 libxcb-xtest0 libxfixes3 linux-libc-dev \
    libasound2t64 libasound2-plugins alsa-utils pulseaudio pulseaudio-utils \
    fonts-dejavu-core fonts-noto-cjk python3 python3-venv tini \
    && rm -rf /var/lib/apt/lists/*

RUN git clone --depth 1 https://github.com/Microsoft/vcpkg.git /opt/vcpkg \
    && /opt/vcpkg/bootstrap-vcpkg.sh -disableMetrics

WORKDIR /app
COPY bot bot
RUN cd bot && cp -n lib/zoomsdk/libmeetingsdk.so lib/zoomsdk/libmeetingsdk.so.1 \
    && cmake -B build -S . --preset debug && cmake --build build -j

COPY pyproject.toml README.md ./
COPY src src
RUN python3 -m venv /opt/venv && /opt/venv/bin/pip install --no-cache-dir .

COPY docker/entry.sh /entry.sh
ENV LD_LIBRARY_PATH=/app/bot/lib/zoomsdk:/app/bot/lib/zoomsdk/qt_libs/Qt/lib \
    QT_LOGGING_RULES="*.debug=false;*.warning=false"
ENTRYPOINT ["/usr/bin/tini", "--", "/entry.sh"]
