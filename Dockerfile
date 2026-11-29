FROM python:3.12-slim-bookworm

# wimlib (WIM bearbeiten), hivex (Registry offline), xorriso (ISO bauen),
# 7z/innoextract/cabextract (Treiberpakete entpacken),
# qemu + samba (Windows-Updates per WinPE/DISM einbauen)
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      wimtools libwin-hivex-perl libhivex-bin xorriso p7zip-full innoextract cabextract ca-certificates \
      qemu-system-x86 qemu-utils seabios ipxe-qemu samba novnc ovmf swtpm swtpm-tools \
 && rm -rf /var/lib/apt/lists/* \
 && useradd -M -s /usr/sbin/nologin clawlite

WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app

ENV DATA_DIR=/data PYTHONUNBUFFERED=1
VOLUME /data
EXPOSE 8080
HEALTHCHECK --interval=60s --timeout=5s CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8080/api/status')" || exit 1
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8080", "--workers", "1"]
