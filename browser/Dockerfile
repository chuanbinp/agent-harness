FROM docker.io/sbx/shell@sha256:8c717c549fb6290283d8544d972d7ebe0b846293a44a9beb33028703a9bc8f0e

USER root
ARG TARGETARCH
ARG AGENT_BROWSER_VERSION=0.45.1
ARG CHROMIUM_VERSION=159.0.8154.112

RUN apt-get update && apt-get install -y --no-install-recommends \
    socat unzip libnss3 libnspr4 libatk-bridge2.0-0 libgtk-3-0 libgbm1 libasound2 \
    libxss1 libxshmfence1 fonts-liberation \
    && rm -rf /var/lib/apt/lists/*

RUN case "$TARGETARCH" in \
      arm64) cli_arch=arm64; chrome_arch=linux-arm64 ;; \
      amd64) cli_arch=x64; chrome_arch=linux64 ;; \
      *) exit 1 ;; \
    esac \
    && curl -fsSL "https://registry.npmjs.org/@agent-browser/cli-linux-${cli_arch}-gnu/-/cli-linux-${cli_arch}-gnu-${AGENT_BROWSER_VERSION}.tgz" \
       | tar -xz -C /usr/local/bin --strip-components=2 package/bin/agent-browser \
    && curl -fsSL "https://storage.googleapis.com/chrome-for-testing-public/${CHROMIUM_VERSION}/${chrome_arch}/chrome-${chrome_arch}.zip" -o /tmp/chromium.zip \
    && unzip -q /tmp/chromium.zip -d /opt \
    && mv "/opt/chrome-${chrome_arch}" /opt/chromium \
    && rm /tmp/chromium.zip

ENV AGENT_BROWSER_EXECUTABLE_PATH=/opt/chromium/chrome
USER agent
RUN agent-browser --version && /opt/chromium/chrome --version
