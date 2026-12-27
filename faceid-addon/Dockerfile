ARG BUILD_FROM
FROM $BUILD_FROM

ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
        python3-venv python3-dev build-essential curl ca-certificates openssl ffmpeg \
        libglib2.0-0 libgl1 libxcb1 libgomp1 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /opt/faceid
COPY licenses/ licenses/
COPY LICENSE .
COPY fetch-models.sh ./
RUN sh fetch-models.sh && sha256sum -c licenses/manifest.sha256
COPY requirements.txt .
RUN python3 -m venv venv \
    && venv/bin/pip install --no-cache-dir --upgrade pip \
    && venv/bin/pip install --no-cache-dir -r requirements.txt && venv/bin/python -c 'import sysconfig; from pathlib import Path; root=Path(sysconfig.get_path("purelib")); images=root/"insightface/data/images"; [p.unlink() for p in images.iterdir() if p.suffix.lower() in (".png",".jpg",".jpeg")]; (root/"insightface/data/objects/meanshape_68.pkl").unlink(missing_ok=True)' \
    && apt-get purge -y build-essential python3-dev && apt-get autoremove -y

RUN if [ "$(dpkg --print-architecture)" = amd64 ]; then apt-get update \
    && apt-get install -y --no-install-recommends intel-opencl-icd ocl-icd-libopencl1 intel-media-va-driver \
    && rm -rf /var/lib/apt/lists/* \
    && venv/bin/pip install --no-cache-dir openvino==2025.4.1; fi

COPY addon_runtime.py independent.py candidate.py entry.py intel_identity.py gallery_audit.py ./
COPY app app
COPY static static
COPY run.sh /
RUN sed -i 's/\r$//' /run.sh && bash -n /run.sh && chmod a+x /run.sh

RUN venv/bin/pip inspect --local > licenses/python-packages.json
RUN dpkg-query -W -f='${binary:Package} ${Version}\n' > licenses/debian-packages.txt
CMD ["/run.sh"]
