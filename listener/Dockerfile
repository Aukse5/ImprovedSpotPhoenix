FROM python:3.11-slim

# nsenter įrankis, per kurį CRIU paleidžiamas VM aplinkoje 
RUN apt-get update \
 && apt-get install -y --no-install-recommends util-linux \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app/ ./app/

# Vykdoma kaip root, nes kontroliniams taškams reikalingos išplėstinės teisės
CMD ["python", "-u", "-m", "app.main"]
