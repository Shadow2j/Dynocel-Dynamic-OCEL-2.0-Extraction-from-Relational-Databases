FROM python:3.12-slim

# pm4py imports matplotlib, which needs a writable config folder for any user
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 MPLCONFIGDIR=/tmp/matplotlib

WORKDIR /src
COPY requirements.lock ./
RUN pip install --no-cache-dir --root-user-action=ignore -r requirements.lock
COPY pyproject.toml README.md ./
COPY dynocel ./dynocel
RUN pip install --no-cache-dir --root-user-action=ignore --no-deps .

USER 1000
# mount the folder with your spec here
WORKDIR /work
ENTRYPOINT ["dynocel"]
CMD ["--help"]
