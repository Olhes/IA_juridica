import { test, expect, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { TerminalModal } from '../../../frontend/src/presentation/components/TerminalModal';

const voice = vi.hoisted(() => ({ speakQuechua: vi.fn(), speakSpanish: vi.fn(), stop: vi.fn() }));
vi.mock('../../../frontend/src/application/legal/use-cases/useSpeech', () => ({
  useTextToSpeech: () => ({ speak: voice.speakSpanish, speaking: false, stop: voice.stop }),
  useQuechuaTextToSpeech: () => ({ speak: voice.speakQuechua, speaking: false, loading: false, stop: voice.stop }),
}));

test('terminal cerrado no renderiza y abierto enfoca la entrada', () => {
  const props = { onSend: vi.fn(), onClose: vi.fn(), messages: [] };
  const { rerender } = render(<TerminalModal {...props} isOpen={false} />);
  expect(screen.queryByRole('textbox')).not.toBeInTheDocument();
  rerender(<TerminalModal {...props} isOpen />); expect(screen.getByRole('textbox')).toHaveFocus();
});
test('terminal envía texto recortado por Enter y no envía espacios', async () => {
  const onSend = vi.fn(); const user = userEvent.setup();
  render(<TerminalModal isOpen onSend={onSend} onClose={vi.fn()} messages={[]} />);
  await user.type(screen.getByRole('textbox'), '   {Enter}'); expect(onSend).not.toHaveBeenCalled();
  await user.clear(screen.getByRole('textbox')); await user.type(screen.getByRole('textbox'), ' consulta {Enter}');
  expect(onSend).toHaveBeenCalledExactlyOnceWith('consulta'); expect(screen.getByRole('textbox')).toHaveValue('');
});
test('terminal cargando bloquea envío y representa mensajes y estado', () => {
  render(<TerminalModal isOpen isLoading onSend={vi.fn()} onClose={vi.fn()} messages={[{ id: 'a', content: 'Texto seguro <script>', isUser: true }]} />);
  expect(screen.getByRole('textbox')).toBeDisabled(); expect(screen.getByText('Texto seguro <script>')).toBeVisible();
  expect(screen.getByText(/procesando respuesta/i)).toBeVisible(); expect(document.querySelector('script')).toBeNull();
});
test('terminal Escape y cerrar notifican cierre y devuelven foco', async () => {
  const close = vi.fn(); const user = userEvent.setup();
  const { rerender } = render(<><button autoFocus>Abrir</button><TerminalModal isOpen onSend={vi.fn()} onClose={close} messages={[]} /></>);
  fireEvent(screen.getByRole('dialog'), new Event('cancel', { bubbles: false, cancelable: true })); expect(close).toHaveBeenCalledTimes(1);
  await user.click(screen.getByRole('button', { name: 'Cerrar' })); expect(close).toHaveBeenCalledTimes(2);
  rerender(<><button>Abrir</button><TerminalModal isOpen={false} onSend={vi.fn()} onClose={close} messages={[]} /></>);
  expect(screen.getByRole('button', { name: 'Abrir' })).toHaveFocus();
});

test('autoplay quechua envía Markdown íntegro para normalizarlo en el backend', () => {
  voice.speakQuechua.mockClear();
  const content = '[Artículo 164-A](https://example.org/norma_(1))';
  render(<TerminalModal isOpen language="quechua" onSend={vi.fn()} onClose={vi.fn()}
    messages={[{ id: 'q1', content, isUser: false }]} />);
  expect(voice.speakQuechua).toHaveBeenCalledExactlyOnceWith(content);
});

test('terminal en modo quechua muestra bienvenida e interfaz en quechua ancashino', () => {
  render(<TerminalModal isOpen language="quechua" onSend={vi.fn()} onClose={vi.fn()} messages={[]} />);
  expect(screen.queryByText('¿En qué puedo ayudarte hoy?')).not.toBeInTheDocument();
  expect(screen.queryByText(/Puedes realizar preguntas sobre pensiones de alimentos/i)).not.toBeInTheDocument();
  expect(screen.getByRole('heading', { level: 3 })).toHaveTextContent(/yanapashayki/i);
  expect(screen.getByText(/tapukuyta atinki/i)).toBeVisible();
  expect(screen.getByPlaceholderText(/kaychaw/i)).toBeVisible();
});

test('no reproduce ni envía audio en quechua cuando está cerrado o al volver a abrir la ventana', () => {
  voice.speakQuechua.mockClear();
  voice.stop.mockClear();
  const msg = { id: 'q2', content: 'Kutichiy quechuapi', isUser: false };
  const { rerender } = render(
    <TerminalModal isOpen={false} language="quechua" onSend={vi.fn()} onClose={vi.fn()} messages={[msg]} />
  );
  expect(voice.speakQuechua).not.toHaveBeenCalled();

  rerender(<TerminalModal isOpen language="quechua" onSend={vi.fn()} onClose={vi.fn()} messages={[]} />);
  rerender(<TerminalModal isOpen={false} language="quechua" onSend={vi.fn()} onClose={vi.fn()} messages={[msg]} />);
  expect(voice.stop).toHaveBeenCalled();

  rerender(<TerminalModal isOpen language="quechua" onSend={vi.fn()} onClose={vi.fn()} messages={[msg]} />);
  expect(voice.speakQuechua).not.toHaveBeenCalled();
});

test('cada respuesta del asistente permite volver a escuchar su audio', async () => {
  voice.speakQuechua.mockClear();
  voice.speakSpanish.mockClear();
  const user = userEvent.setup();
  const msg1 = { id: 'm1', content: 'Ñawpaq kutichiy', isUser: false };
  const msg2 = { id: 'm2', content: 'Qhipa kutichiy', isUser: false };
  render(<TerminalModal isOpen language="quechua" onSend={vi.fn()} onClose={vi.fn()} messages={[msg1, msg2]} />);
  voice.speakQuechua.mockClear();

  const buttons = screen.getAllByRole('button', { name: 'Uyariy' });
  expect(buttons).toHaveLength(2);
  await user.click(buttons[0]);
  expect(voice.speakQuechua).toHaveBeenCalledExactlyOnceWith('Ñawpaq kutichiy');
});
