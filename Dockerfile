FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
RUN apt-get update && apt-get install -y --no-install-recommends fonts-dejavu-core curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Cut-out model weights, baked in: nothing is downloaded at run time and no photo leaves the box.
ARG CUTOUT_MODEL=birefnet-general
ENV CUTOUT_MODEL=$CUTOUT_MODEL U2NET_HOME=/app/models
RUN python -c "import os; from rembg import new_session; new_session(os.environ['CUTOUT_MODEL'])" \
    && chmod -R a+rX /app/models

COPY app ./app
COPY prompts ./prompts

RUN useradd -u 1000 -m wardrobe && mkdir -p /app/data && chown -R wardrobe /app/data
USER wardrobe

EXPOSE 8000
HEALTHCHECK --interval=60s --timeout=5s --start-period=20s CMD curl -fs http://localhost:8000/health || exit 1
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
