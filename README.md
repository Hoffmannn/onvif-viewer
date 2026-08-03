# ONVIF Monitor (Windows)

Monitor 2×2 com descoberta ONVIF, stream RTSP, PTZ, gravação leve e timeline.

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
| Selecionar câmera | Clique (setas PTZ no canto) |
| Mover PTZ | Segurar seta ou teclado |
| Ampliar 1×1 | Duplo clique |
| Timeline / gravação | Barra inferior (voltar no tempo) |
| AO VIVO | Botão na barra inferior |
| Slot vazio | A cada 30s busca novas câmeras |
| Redescobrir | `R` |
| Sair | `Q` / `Esc` / fechar janela |

### Gravação

- Todas as câmeras são gravadas em `recordings/` com FFmpeg **`-c copy`** (sem reencode)
- Inclui **vídeo + áudio** (quando a câmera enviar áudio)
- Segmentos de ~**1 GB** (`segment_max_mb` em `config.json`; corte por tempo equivalente, pois este FFmpeg não tem `-segment_size`)
- Limite de disco: `max_recordings_gb` (padrão **30**)
- Ao ultrapassar o limite, os arquivos **mais antigos** são apagados automaticamente

### Áudio

- **Live:** botão de alto-falante em cada câmera (padrão **desligado**); clique para ouvir / mutar
- **Gravação:** sempre com áudio (independente do botão live)
- **Playback:** áudio da câmera selecionada ao dar play na timeline
- Dependência: `sounddevice` (`pip install -r requirements.txt`)
