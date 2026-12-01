FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY web_server.py .
ENV PORT=8000
EXPOSE 8000
CMD ["python", "web_server.py"]
