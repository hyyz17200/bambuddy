import { act, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import i18n from '../../i18n';
import { render } from '../utils';

function emit(type: string, id: number, reason?: string) {
  act(() => {
    window.dispatchEvent(new CustomEvent('bambuddy:dispatch-toast', {
      detail: { type, queue_item_id: id, file_name: `job-${id}.3mf`, reason },
    }));
  });
}

function hold() {
  emit('queue_item_uploading', 1);
  emit('queue_item_failed', 1, 'previous_print_failed');
}

describe('Previous print failed during upload', () => {
  afterEach(async () => {
    vi.useRealTimers();
    await i18n.changeLanguage('en');
  });

  it('shows the reason in Chinese and closes when dispatch ends', async () => {
    await i18n.changeLanguage('zh-CN');
    vi.useFakeTimers();
    render(<div />);
    hold();
    expect(screen.getByText('1 个任务已暂缓')).toBeInTheDocument();
    expect(screen.getByTestId('dispatch-toast-status-1')).toHaveTextContent('已暂缓');
    expect(screen.getByTestId('dispatch-toast-job-1')).toHaveTextContent('上次打印失败或中止，任务仍在队列中');
    expect(screen.getByTestId('dispatch-toast-wrapper')).not.toHaveTextContent(/派发失败|1\/1 已完成|previous_print_failed/);
    act(() => { vi.advanceTimersByTime(3501); });
    expect(screen.queryByTestId('dispatch-toast-wrapper')).toBeNull();
  });

  it('distinguishes held jobs from failed uploads in the same batch', () => {
    render(<div />);
    emit('queue_item_uploading', 2);
    hold();
    expect(screen.getByText('1 on hold · 0 started · 0 failed · 1 processing')).toBeInTheDocument();
    emit('queue_item_failed', 2, 'upload_failed');
    expect(screen.getByTestId('dispatch-toast-status-1')).toHaveTextContent('On hold');
    expect(screen.getByTestId('dispatch-toast-job-1')).toHaveTextContent('still in the queue');
    expect(screen.getByTestId('dispatch-toast-status-2')).toHaveTextContent('Failed');
    expect(screen.getByTestId('dispatch-toast-job-2')).toHaveTextContent('Upload to printer failed');
    expect(screen.getByText('1 on hold · 0 started · 1 failed · 0 processing')).toBeInTheDocument();
  });

  it('falls back to English for the hold while leaving cancellation handling alone', async () => {
    await i18n.changeLanguage('de');
    render(<div />);
    hold();
    expect(screen.getByTestId('dispatch-toast-status-1')).toHaveTextContent('On hold');
    expect(screen.getByTestId('dispatch-toast-job-1')).toHaveTextContent('still in the queue');
    emit('queue_item_uploading', 2);
    emit('queue_item_failed', 2, 'cancelled_mid_dispatch');
    expect(screen.getByTestId('dispatch-toast-status-2')).toHaveTextContent(i18n.t('dispatchToast.status.failed'));
    expect(screen.getByTestId('dispatch-toast-job-2')).toHaveTextContent(i18n.t('dispatchToast.failed.generic'));
  });

  it('keeps a retried upload visible past the previous dismissal timer', () => {
    vi.useFakeTimers();
    render(<div />);
    hold();
    emit('queue_item_uploading', 1);
    act(() => { vi.advanceTimersByTime(3501); });
    expect(screen.getByTestId('dispatch-toast-status-1')).toHaveTextContent('Processing');
    expect(screen.getByTestId('dispatch-toast-wrapper')).not.toHaveTextContent(/on hold|still in the queue/i);
    emit('queue_item_acked', 1);
    expect(screen.getByTestId('dispatch-toast-status-1')).toHaveTextContent('Completed');
    act(() => { vi.advanceTimersByTime(3501); });
    expect(screen.queryByTestId('dispatch-toast-wrapper')).toBeNull();
  });
});
