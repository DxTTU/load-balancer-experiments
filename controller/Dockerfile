FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt requirements-ml.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY forecasters.py controller.py ./
ENV PYTHONUNBUFFERED=1
CMD ["python", "controller.py"]
