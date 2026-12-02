FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
    libsndfile1 \
    ffmpeg \
    gcc \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# PANNs CNN14 embedding stack (default similarity space). CUDA torch for the host V100
# (sm_70): pinned to the cu124 build — host driver 550 tops out at CUDA 12.4, and newer
# CUDA builds drop Volta. Falls back to CPU if no GPU is visible. --no-deps on panns so
# it can't swap torch out or drag in matplotlib (stubbed in embeddings.py).
RUN pip install --no-cache-dir torch==2.6.0 --index-url https://download.pytorch.org/whl/cu124 \
    && pip install --no-cache-dir --no-deps panns-inference torchlibrosa

# Pre-fetch the CNN14 checkpoint + label file so inference works offline at runtime.
RUN python -c "import os, urllib.request; os.makedirs('/root/panns_data', exist_ok=True); \
    urllib.request.urlretrieve('http://storage.googleapis.com/us_audioset/youtube_corpus/v1/csv/class_labels_indices.csv', '/root/panns_data/class_labels_indices.csv'); \
    urllib.request.urlretrieve('https://zenodo.org/record/3987831/files/Cnn14_mAP%3D0.431.pth?download=1', '/root/panns_data/Cnn14_mAP=0.431.pth')"

COPY app/ ./app/

CMD ["python", "-m", "app.main"]
