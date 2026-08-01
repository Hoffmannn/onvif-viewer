# ONVIF Monitor (Windows)

Monitor 2×2 com descoberta ONVIF, stream **RTSP contínuo** (FFmpeg), PTZ e reconnect automático.

## Requisitos

- Node.js (discovery + PTZ ONVIF)
- Python 3
- FFmpeg (`winget install Gyan.FFmpeg`)

## Uso

```bash
npm install
pip install -r requirements.txt
```

Duplo clique em `start-viewer.bat` **ou** `npm start`

### Controles

| Ação | Como |
|------|------|
| Selecionar câmera | Clique (aparecem setas PTZ) |
| Mover PTZ | Segurar seta na tela ou setas do teclado |
| Ampliar 1×1 | Duplo clique |
| Voltar ao 2×2 | Duplo clique de novo |
| Slot vazio | A cada 30s busca novas câmeras ONVIF |
| Redescobrir | `R` |
| Janela cheia | `F` |
| Sair | `Q` / `Esc` |

Se o sinal cair, o viewer reconecta sozinho com backoff.
