# glibc-based image on purpose: httpcloak ships a native library, and slim (Debian) is the safest target for it
FROM python:3.15-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    # keep the TLD lists that tldextract/urlextract download on the persistent volume
    XDG_CACHE_HOME=/home/botuser/data/.cache \
    TLDEXTRACT_CACHE=/home/botuser/data/.cache/tldextract

# 568 is the "apps" user/group on TrueNAS SCALE, so host-path datasets are easy to permission
RUN groupadd --gid 568 botuser \
 && useradd --uid 568 --gid 568 --create-home --shell /usr/sbin/nologin botuser

WORKDIR /home/botuser

COPY requirements.txt .
RUN pip install -r requirements.txt

COPY --chown=botuser:botuser bot.py .
RUN mkdir -p data && chown botuser:botuser data

USER botuser

# exec form so python is PID 1 and gets SIGTERM -> PTB flushes bot.persist on shutdown
CMD ["python", "bot.py"]
