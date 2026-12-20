@echo off
rem Simmy does not bundle or download local speech models.
echo Simmy uses Google Gemini audio transcription (gemini:gemini-3.5-flash-lite) over HTTPS with zero local model downloads. 1>&2
echo Local speech model downloads (Whisper, Parakeet, Canary, onnxruntime) are disabled. 1>&2
echo Set GEMINI_API_KEY and pass --stt gemini:gemini-3.5-flash-lite instead. 1>&2
exit /b 2
