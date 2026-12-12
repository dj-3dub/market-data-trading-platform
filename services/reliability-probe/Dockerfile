FROM python:3.15-slim
WORKDIR /app
RUN pip install --no-cache-dir prometheus-client==0.26.0
COPY probe.py .
USER 65534
CMD ["python", "probe.py"]
