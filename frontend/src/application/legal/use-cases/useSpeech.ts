import { useState, useRef, useCallback, useEffect } from 'react';

const VOICE_LANG = 'es-PE'; // Español Perú para Web Speech API
const API_BASE = process.env.NEXT_PUBLIC_API_URL ?? 'http://localhost:8000';

export function useSpeechToText(onFinalText: (text: string) => void, onEnd?: () => void) {
  const [listening, setListening] = useState(false);
  const [interim, setInterim] = useState('');
  const recRef = useRef<any>(null);
  const callbackRef = useRef(onFinalText);
  const onEndRef = useRef(onEnd);
  callbackRef.current = onFinalText;
  onEndRef.current = onEnd;

  const supported =
    typeof window !== 'undefined' &&
    !!((window as any).SpeechRecognition || (window as any).webkitSpeechRecognition);

  console.log('[useSpeechToText] supported:', supported);
  console.log('[useSpeechToText] SpeechRecognition:', typeof window !== 'undefined' ? (window as any).SpeechRecognition : 'N/A');
  console.log('[useSpeechToText] webkitSpeechRecognition:', typeof window !== 'undefined' ? (window as any).webkitSpeechRecognition : 'N/A');

  const start = useCallback(() => {
    console.log('[useSpeechToText] start() called');
    if (!supported) {
      alert('Tu navegador no soporta voz. Usa Chrome o Edge.');
      return;
    }
    const SR = (window as any).SpeechRecognition || (window as any).webkitSpeechRecognition;
    console.log('[useSpeechToText] Creating SpeechRecognition instance');
    const rec = new SR();
    rec.lang = VOICE_LANG;
    rec.interimResults = true;
    rec.continuous = false;

    rec.onresult = (e: any) => {
      let finalText = '';
      let partial = '';
      for (let i = e.resultIndex; i < e.results.length; i++) {
        const t = e.results[i][0].transcript;
        if (e.results[i].isFinal) finalText += t;
        else partial += t;
      }
      setInterim(partial);
      if (finalText) callbackRef.current(finalText.trim());
    };
    rec.onend = () => {
      console.log('[useSpeechToText] onend');
      setListening(false);
      setInterim('');
      onEndRef.current?.();
    };
    rec.onerror = (e: any) => {
      console.error('[useSpeechToText] Error de voz:', e.error);
      if (e.error === 'not-allowed') alert('Permite el micrófono en el navegador.');
      setListening(false);
    };

    recRef.current = rec;
    console.log('[useSpeechToText] Starting recognition');
    rec.start();
    setListening(true);
  }, [supported]);

  const stop = useCallback(() => recRef.current?.stop(), []);

  return { supported, listening, interim, start, stop };
}

/* ───────── TEXTO → VOZ (la IA habla) ───────── */
function limpiarTexto(md: string) {
  return md
    .replace(/```[\s\S]*?```/g, ' ')
    .replace(/[*_#>`~]/g, '')
    .replace(/\[([^\]]+)\]\([^)]+\)/g, '$1')
    .replace(/\s+/g, ' ')
    .trim();
}

export function useTextToSpeech() {
  const [speaking, setSpeaking] = useState(false);
  const supported = typeof window !== 'undefined' && 'speechSynthesis' in window;

  const stop = useCallback(() => {
    if (!supported) return;
    window.speechSynthesis.cancel();
    setSpeaking(false);
  }, [supported]);

  const speak = useCallback(
    (text: string) => {
      if (!supported) return;
      window.speechSynthesis.cancel();

      const voices = window.speechSynthesis.getVoices();
      const voice =
        voices.find((v) => v.lang === 'es-PE') ||
        voices.find((v) => v.lang === 'es-419') ||
        voices.find((v) => v.lang.startsWith('es'));

      // Se divide en frases porque Chrome corta los textos muy largos.
      const frases = limpiarTexto(text).match(/[^.!?]+[.!?]*/g) || [];
      frases.forEach((frase, i) => {
        const u = new SpeechSynthesisUtterance(frase.trim());
        u.lang = VOICE_LANG;
        if (voice) u.voice = voice;
        u.rate = 0.95;
        if (i === 0) u.onstart = () => setSpeaking(true);
        if (i === frases.length - 1) {
          u.onend = () => setSpeaking(false);
          u.onerror = () => setSpeaking(false);
        }
        window.speechSynthesis.speak(u);
      });
    },
    [supported],
  );

  useEffect(() => () => stop(), [stop]);

  return { supported, speaking, speak, stop };
}

/* ───────── TEXTO → VOZ PARA QUECHUA (MMS-TTS PROGRESIVO) ───────── */
const QUECHUA_TTS_MAX_CHUNK_CHARS = 180;
const QUECHUA_TTS_CACHE_MAX = 32;

export function splitQuechuaTtsChunks(
  rawText: string,
  maxChars: number = QUECHUA_TTS_MAX_CHUNK_CHARS,
): string[] {
  const cleaned = limpiarTexto(rawText);
  if (!cleaned) return [];
  if (cleaned.length <= maxChars) return [cleaned];

  const sentences = cleaned
    .split(/(?<=[.!?;:])\s+/)
    .map((s) => s.trim())
    .filter(Boolean);

  const chunks: string[] = [];
  let current = '';

  const flush = () => {
    if (current) {
      chunks.push(current);
      current = '';
    }
  };

  for (const sentence of sentences) {
    if (sentence.length <= maxChars) {
      if (current && current.length + 1 + sentence.length <= maxChars) {
        current = `${current} ${sentence}`;
      } else {
        flush();
        current = sentence;
      }
      continue;
    }

    flush();
    for (const word of sentence.split(/\s+/)) {
      if (word.length > maxChars) {
        flush();
        for (let i = 0; i < word.length; i += maxChars) {
          chunks.push(word.slice(i, i + maxChars));
        }
      } else if (current && current.length + 1 + word.length <= maxChars) {
        current = `${current} ${word}`;
      } else {
        flush();
        current = word;
      }
    }
    flush();
  }

  flush();
  return chunks;
}

export function useQuechuaTextToSpeech() {
  const [speaking, setSpeaking] = useState(false);
  const [loading, setLoading] = useState(false);
  const audioRef = useRef<HTMLAudioElement | null>(null);
  const audioUrlRef = useRef<string | null>(null);
  const abortRef = useRef<AbortController | null>(null);
  const runIdRef = useRef(0);
  const blobCacheRef = useRef<Map<string, Blob>>(new Map());

  const releaseAudio = useCallback(() => {
    if (audioRef.current) {
      audioRef.current.onplay = null;
      audioRef.current.onended = null;
      audioRef.current.onerror = null;
      audioRef.current.pause();
      audioRef.current.currentTime = 0;
      audioRef.current = null;
    }
    if (audioUrlRef.current) {
      URL.revokeObjectURL(audioUrlRef.current);
      audioUrlRef.current = null;
    }
  }, []);

  const stop = useCallback(() => {
    runIdRef.current += 1;
    if (abortRef.current) {
      abortRef.current.abort();
      abortRef.current = null;
    }
    releaseAudio();
    setLoading(false);
    setSpeaking(false);
  }, [releaseAudio]);

  const fetchChunkAudio = useCallback(async (chunk: string, signal: AbortSignal): Promise<Blob> => {
    const cached = blobCacheRef.current.get(chunk);
    if (cached) {
      blobCacheRef.current.delete(chunk);
      blobCacheRef.current.set(chunk, cached);
      return cached;
    }

    const response = await fetch(`${API_BASE}/tts/synthesize`, {
      method: 'POST',
      credentials: 'include',
      signal,
      headers: {
        'Content-Type': 'application/json',
      },
      body: JSON.stringify({
        text: chunk,
        language: 'quechua',
      }),
    });

    if (!response.ok) {
      throw new Error(`Failed to synthesize audio: ${response.status}`);
    }

    const blob = await response.blob();
    blobCacheRef.current.set(chunk, blob);
    if (blobCacheRef.current.size > QUECHUA_TTS_CACHE_MAX) {
      const oldestKey = blobCacheRef.current.keys().next().value;
      if (oldestKey !== undefined) {
        blobCacheRef.current.delete(oldestKey);
      }
    }
    return blob;
  }, []);

  const playBlob = useCallback(
    (blob: Blob, runId: number): Promise<void> =>
      new Promise((resolve, reject) => {
        if (runId !== runIdRef.current) {
          resolve();
          return;
        }
        releaseAudio();
        const audioUrl = URL.createObjectURL(blob);
        audioUrlRef.current = audioUrl;
        const audio = new Audio(audioUrl);
        audioRef.current = audio;

        audio.onplay = () => {
          if (runId === runIdRef.current) {
            setLoading(false);
            setSpeaking(true);
          }
        };
        audio.onended = () => {
          releaseAudio();
          resolve();
        };
        audio.onerror = () => {
          releaseAudio();
          reject(new Error('Audio playback failed'));
        };

        const playPromise = audio.play();
        if (playPromise && typeof playPromise.catch === 'function') {
          playPromise.catch((err) => {
            releaseAudio();
            reject(err);
          });
        }
      }),
    [releaseAudio],
  );

  const speak = useCallback(
    async (text: string) => {
      const chunks = splitQuechuaTtsChunks(text);
      if (chunks.length === 0) return;

      stop();
      const runId = runIdRef.current;
      const controller = new AbortController();
      abortRef.current = controller;
      setLoading(true);

      try {
        let nextPromise: Promise<Blob> | null = fetchChunkAudio(chunks[0], controller.signal);

        for (let i = 0; i < chunks.length; i += 1) {
          if (runId !== runIdRef.current) return;
          const currentBlob = await nextPromise!;
          if (runId !== runIdRef.current) return;

          // Prefetch next sentence while current audio plays so transitions stay seamless.
          nextPromise =
            i + 1 < chunks.length ? fetchChunkAudio(chunks[i + 1], controller.signal) : null;

          await playBlob(currentBlob, runId);
        }
      } catch (error) {
        if ((error as Error)?.name === 'AbortError' || runId !== runIdRef.current) {
          return;
        }
        console.error('Error en TTS de Quechua:', error);
        alert('Error al generar audio en Quechua: ' + (error as Error).message);
      } finally {
        if (runId === runIdRef.current) {
          abortRef.current = null;
          setLoading(false);
          setSpeaking(false);
        }
      }
    },
    [fetchChunkAudio, playBlob, stop],
  );

  useEffect(() => () => stop(), [stop]);

  return { supported: true, speaking, loading, speak, stop };
}
