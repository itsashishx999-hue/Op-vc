FROM python:3.11-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg gcc build-essential \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
RUN pip install --no-cache-dir pyrofork==2.3.69 tgcrypto py-tgcalls==3.0.1 edge-tts gTTS aiohttp
COPY main.py .
CMD ["python", "main.py"]
