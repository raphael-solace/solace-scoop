FROM python:3.12-slim
WORKDIR /app
RUN pip install --no-cache-dir 'boto3>=1.40,<2' 'aiohttp>=3.13.3,<4'
COPY --chmod=0444 relay.py ./
USER 65532:65532
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
CMD ["python", "relay.py"]
