FROM python:3.11-slim

WORKDIR /app

# Gerekli sistem kütüphaneleri
RUN apt-get update && apt-get install -y \
    build-essential \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# Sunucuyu başlat (Port 8000)
CMD ["uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8000"]
