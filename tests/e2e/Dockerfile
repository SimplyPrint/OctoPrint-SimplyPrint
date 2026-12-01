# End-to-end test image: a given OctoPrint version plus the plugin from the
# build context. The image is built with network access, but the tests run
# with `--network none`, so nothing reaches SimplyPrint or anywhere else.
ARG PYTHON_VERSION=3.13
FROM python:${PYTHON_VERSION}-slim

ARG OCTOPRINT_VERSION=2.0.2
# Extra pip requirements, used to pin dependencies that older OctoPrint
# releases don't pin themselves (see run.sh)
ARG EXTRA_PINS=""
# OctoPrint 1.x depends on netifaces, which has to be compiled
RUN apt-get update \
    && apt-get install -y --no-install-recommends gcc libc6-dev \
    && rm -rf /var/lib/apt/lists/*
# OctoPrint 1.x still imports pkg_resources, which setuptools 81 removed
RUN python -m venv /opt/octoprint \
    && /opt/octoprint/bin/pip install --no-cache-dir --upgrade pip "setuptools>=68,<81" wheel \
    && /opt/octoprint/bin/pip install --no-cache-dir "OctoPrint==${OCTOPRINT_VERSION}" "setuptools>=68,<81" ${EXTRA_PINS}

# Install the plugin the same way users do (pip, entry point "SimplyPrint").
COPY . /src/plugin
RUN /opt/octoprint/bin/pip install --no-cache-dir --no-build-isolation /src/plugin \
    && rm -rf /src/plugin/build

COPY tests/e2e/scenario.py /e2e/scenario.py

ENV PATH=/opt/octoprint/bin:$PATH
WORKDIR /e2e
ENTRYPOINT ["python", "/e2e/scenario.py"]
