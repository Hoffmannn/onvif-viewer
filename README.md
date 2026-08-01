# ONVIF Monitor (Windows)

Monitor 2×2 com descoberta ONVIF e stream **RTSP contínuo** via FFmpeg.

## Requisitos

- Node.js (discovery ONVIF)
- Python 3
- FFmpeg (`winget install Gyan.FFmpeg`)

## Uso

```bash
npm install
pip install -r requirements.txt
```

Duplo clique em `start-viewer.bat` **ou**:

```bash
npm start
```

Teclas: `R` rediscobrir · `F` tela cheia · `Q` sair

Só descobrir (JSON no terminal):

```bash
npm run discover
```
