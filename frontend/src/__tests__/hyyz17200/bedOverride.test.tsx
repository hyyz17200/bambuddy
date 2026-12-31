import { beforeEach, expect, it, vi } from 'vitest';
import { fireEvent, screen, waitFor } from '@testing-library/react';
import { http, HttpResponse } from 'msw';
import { PrintModal } from '../../components/PrintModal';
import { render } from '../utils';
import { server } from '../mocks/server';

const submissions: Record<string, unknown>[] = [];
const preview = '/api/v1/hyyz17200/bed-override';

beforeEach(() => {
  submissions.length = 0;
  server.use(
    http.get(preview, () => HttpResponse.json({ first: 65, later: 70, maximum: 100 })),
    http.get('/api/v1/printers/', () => HttpResponse.json([1, 2].map(id => ({
      id, name: 'Demo ' + id, model: 'A1', enabled: true, is_active: true,
    })))),
    http.get('/api/v1/archives/:id/plates', () => HttpResponse.json({ is_multi_plate: false, plates: [] })),
    http.get('/api/v1/archives/:id/filament-requirements', () => HttpResponse.json({ filaments: [] })),
    http.get('/api/v1/printers/:id/status', () => HttpResponse.json({ connected: true, state: 'IDLE', ams: [], vt_tray: [] })),
    http.post('/api/v1/queue/batches', () => HttpResponse.json({ id: 8 })),
    http.post('/api/v1/queue/', async ({ request }) => {
      submissions.push(await request.json() as Record<string, unknown>);
      return HttpResponse.json({ id: submissions.length, status: 'pending' });
    }),
  );
});

function open(ids = [1]) {
  return render(<PrintModal mode="create" archiveId={1} archiveName="Sample"
    initialSelectedPrinterIds={ids} onClose={vi.fn()} />);
}

const checkbox = () => screen.getByLabelText('Change bed temperature');
const submit = () => document.querySelector('button[type="submit"]') as HTMLButtonElement;

it('sends the same choice to each printer and starts fresh on reprint', async () => {
  const modal = open([1, 2]);
  expect(checkbox()).not.toBeChecked();
  fireEvent.click(checkbox());
  const first = await screen.findByRole('spinbutton', { name: /First layer/ });
  fireEvent.change(first, { target: { value: '101' } });
  expect(submit()).toBeDisabled();
  fireEvent.change(first, { target: { value: '75' } });
  await waitFor(() => expect(submit()).toBeEnabled());
  fireEvent.click(submit());
  await waitFor(() => expect(submissions).toHaveLength(2));
  expect(submissions.map(s => s.hyyz17200_bed)).toEqual(Array(2).fill({ first: 75, later: 70 }));
  modal.unmount();
  open();
  expect(checkbox()).not.toBeChecked();
  expect(screen.queryByText('File 65')).not.toBeInTheDocument();
});

it('is sent next to "External spool only"', async () => {
  open();
  fireEvent.click(await screen.findByRole('button', { name: 'External spool only' }));
  fireEvent.click(checkbox());
  fireEvent.change(await screen.findByRole('spinbutton', { name: /First layer/ }), { target: { value: '75' } });
  await waitFor(() => expect(submit()).toBeEnabled());
  fireEvent.click(submit());
  await waitFor(() => expect(submissions).toHaveLength(1));
  expect(submissions[0]).toMatchObject({ hyyz17200_bed: { first: 75, later: 70 }, external_spool_only: true });
});

it('leaves unsupported files printable without the override', async () => {
  server.use(http.get(preview, () => HttpResponse.json({ reason: 'mismatch' })));
  open();
  fireEvent.click(checkbox());
  await screen.findByText('Initial bed temperatures disagree.');
  expect(checkbox()).not.toBeChecked();
  await waitFor(() => expect(submit()).toBeEnabled());
  fireEvent.click(submit());
  await waitFor(() => expect(submissions).toHaveLength(1));
  expect(submissions[0]).not.toHaveProperty('hyyz17200_bed');
});

it('disables later layers on a one-layer part', async () => {
  server.use(http.get(preview, () => HttpResponse.json({ first: 65, later: null, maximum: 100 })));
  open();
  fireEvent.click(checkbox());
  await screen.findByText('Single layer');
  expect(screen.getByRole('spinbutton', { name: /Later layers/ })).toBeDisabled();
});

it('does not inspect a group of files', async () => {
  const read = vi.fn();
  server.use(http.get(preview, () => {
    read();
    return HttpResponse.json({ first: 65, later: 70, maximum: 100 });
  }));
  render(<PrintModal mode="create" libraryFileId={1} archiveName="Sample"
    variantFiles={[1, 2].map(id => ({ id, filename: id + '.gcode.3mf', sliced_for_model: 'A1' }))}
    onClose={vi.fn()} />);
  await screen.findByText('Select one file and one plate.');
  expect(checkbox()).toBeDisabled();
  expect(read).not.toHaveBeenCalled();
});

it('keeps the saved override when the only plate loads after opening an unnumbered job', async () => {
  server.use(
    http.get('/api/v1/archives/:id/plates', () => HttpResponse.json({ is_multi_plate: false, plates: [{ index: 3, name: 'Plate 3' }] })),
    http.get(preview, ({ request }) => HttpResponse.json({
      first: new URL(request.url).searchParams.get('plate_id') === '3' ? 65 : 60, later: 70, maximum: 100,
    })),
    http.patch('/api/v1/queue/42', async ({ request }) => {
      submissions.push(await request.json() as Record<string, unknown>);
      return HttpResponse.json({ id: 42 });
    }),
  );
  const job = {
    id: 42, archive_id: 1, printer_id: 1, plate_id: null, status: 'pending',
    hyyz17200_bed: { first: 75, later: 73, original_first: 65, original_later: 70 },
  } as import('../../api/client').PrintQueueItem;
  render(<PrintModal mode="edit-queue-item" archiveId={1} queueItem={job} archiveName="Sample" onClose={vi.fn()} />);
  await screen.findByText('File 65');
  await waitFor(() => expect(submit()).toBeEnabled());
  fireEvent.click(submit());
  await waitFor(() => expect(submissions).toHaveLength(1));
  expect(submissions[0].hyyz17200_bed).toEqual({ first: 75, later: 73 });
});

it('edits the existing queue choice separately from the original temperatures', async () => {
  server.use(http.patch('/api/v1/queue/42', async ({ request }) => {
    submissions.push(await request.json() as Record<string, unknown>);
    return HttpResponse.json({ id: 42 });
  }));
  const job = {
    id: 42, archive_id: 1, printer_id: 1, plate_id: 1, status: 'pending',
    hyyz17200_bed: { first: 75, later: 73, original_first: 65, original_later: 70 },
  } as import('../../api/client').PrintQueueItem;
  render(<PrintModal mode="edit-queue-item" archiveId={1} queueItem={job} archiveName="Sample" onClose={vi.fn()} />);
  await screen.findByText('File 65');
  expect(checkbox()).toBeChecked();
  const later = screen.getByRole('spinbutton', { name: /Later layers/ });
  expect(later).toHaveValue(73);
  fireEvent.change(later, { target: { value: '74' } });
  await waitFor(() => expect(submit()).toBeEnabled());
  fireEvent.click(submit());
  await waitFor(() => expect(submissions).toHaveLength(1));
  expect(submissions[0].hyyz17200_bed).toEqual({ first: 75, later: 74 });
});

const job = { id: 42, archive_id: 1, printer_id: 1, plate_id: 1, status: 'pending' } as import('../../api/client').PrintQueueItem;
function edit(saved = false, plate = 1) {
  server.use(http.patch('/api/v1/queue/42', async ({ request }) => {
    submissions.push(await request.json() as Record<string, unknown>);
    return HttpResponse.json({ id: 42 });
  }));
  const values = saved ? { first: 75, later: 73, original_first: 65, original_later: 70 } : null;
  return render(<PrintModal mode="edit-queue-item" archiveId={1} queueItem={{ ...job, plate_id: plate, hyyz17200_bed: values }}
    archiveName="Sample" onClose={vi.fn()} />);
}

// Exact request bodies captured from 6abf1adc0 with the same mocked endpoints.
it.each(['create', 'edit'])('does not inspect or change the %s request when unchecked', async mode => {
  const read = vi.fn();
  server.use(http.get(preview, () => { read(); return HttpResponse.error(); }));
  if (mode === 'create') open();
  else edit();
  await waitFor(() => expect(submit()).toBeEnabled());
  expect(checkbox()).not.toBeChecked();
  expect(screen.queryByRole('spinbutton', { name: /First layer/ })).not.toBeInTheDocument();
  fireEvent.click(submit());
  await waitFor(() => expect(submissions).toHaveLength(1));
  expect(read).not.toHaveBeenCalled();
  const common = {
    printer_id: 1, target_model: null, target_location: null, gcode_injection: false, label: '',
    bed_levelling: 'auto', flow_cali: 'auto', vibration_cali: true, layer_inspect: false, timelapse: false,
    nozzle_offset_cali: 'auto', confirm_outcome: false, preheat_override: 'inherit', preheat_chamber_target_override: null,
  };
  expect(submissions[0]).toEqual(mode === 'create' ? {
    ...common, archive_id: 1, require_previous_success: false, auto_off_after: false, manual_start: false,
    plate_id: null, insert_at_top: true, insert_position: 1,
  } : {
    ...common, filament_overrides: null, nozzle_rack_choice: null, plate_id: 1, scheduled_time: null, clears_plate: false, external_spool_only: false,
  });
});

it('keeps an unreadable saved choice until the user explicitly removes it', async () => {
  server.use(http.get(preview, () => HttpResponse.error()));
  edit(true);
  await screen.findByText(/Uncheck to remove/);
  expect(screen.getByRole('spinbutton', { name: /First layer/ })).toHaveValue(75);
  expect(checkbox()).toBeChecked();
  expect(submit()).toBeDisabled();
  fireEvent.click(checkbox());
  await waitFor(() => expect(submit()).toBeEnabled());
  fireEvent.click(submit());
  await waitFor(() => expect(submissions).toHaveLength(1));
  expect(submissions[0].hyyz17200_bed).toBeNull();
});

it('cancels a pending read, ignores its late answer and resets edits on recheck', async () => {
  let release!: () => void;
  const pending = new Promise<void>(resolve => { release = resolve; });
  const read = vi.fn();
  server.use(http.get(preview, async () => {
    read();
    if (read.mock.calls.length === 1) {
      await pending;
      return HttpResponse.json({ reason: 'mismatch' });
    }
    return HttpResponse.json({ first: 65, later: 70, maximum: 100 });
  }));
  open();
  await waitFor(() => expect(submit()).toBeEnabled());
  fireEvent.click(checkbox());
  await screen.findByText('Reading plate temperatures…');
  expect(submit()).toBeDisabled();
  await waitFor(() => expect(read).toHaveBeenCalledTimes(1));
  fireEvent.click(checkbox());
  expect(submit()).toBeEnabled();
  fireEvent.click(checkbox());
  const input = await screen.findByRole('spinbutton', { name: /First layer/ });
  release();
  fireEvent.change(input, { target: { value: '81' } });
  fireEvent.click(checkbox());
  expect(screen.queryByText('File 65')).not.toBeInTheDocument();
  fireEvent.click(checkbox());
  expect(await screen.findByRole('spinbutton', { name: /First layer/ })).toHaveValue(65);
  expect(read).toHaveBeenCalledTimes(3);
  expect(screen.queryByText('Initial bed temperatures disagree.')).not.toBeInTheDocument();
});

it('clears the old reason and values on file changes', async () => {
  server.use(http.get(preview, ({ request }) => HttpResponse.json(
    new URL(request.url).searchParams.get('archive_id') === '1' ? { reason: 'packed' } : { first: 62, later: 69, maximum: 100 },
  )));
  const file = (id: number) => <PrintModal mode="create" archiveId={id} archiveName="Sample" initialSelectedPrinterIds={[1]} onClose={vi.fn()} />;
  const modal = render(file(1));
  fireEvent.click(checkbox());
  await screen.findByText(/multiple runs/);
  modal.rerender(file(2));
  expect(screen.queryByText(/multiple runs/)).not.toBeInTheDocument();
  fireEvent.click(checkbox());
  await screen.findByText('File 62');
  modal.rerender(file(1));
  expect(checkbox()).not.toBeChecked();
  expect(screen.queryByText('File 62')).not.toBeInTheDocument();
});

it('blocks an unsupported P1 without reading the file', async () => {
  const read = vi.fn();
  server.use(
    http.get(preview, () => { read(); return HttpResponse.error(); }),
    http.get('/api/v1/printers/', () => HttpResponse.json([{ id: 1, name: 'P1P', model: 'P1P', is_active: true, enabled: true }])),
  );
  open();
  await screen.findByText(/This P1 model/);
  expect(checkbox()).toBeDisabled();
  expect(read).not.toHaveBeenCalled();
});

it('blocks multiple plates and discards a late response from the previous plate', async () => {
  let release!: () => void;
  const pending = new Promise<void>(resolve => { release = resolve; });
  const read = vi.fn();
  server.use(
    http.get('/api/v1/archives/:id/plates', () => HttpResponse.json({
      is_multi_plate: true, plates: [1, 2].map(index => ({ index, name: 'Part ' + index, objects: [], filaments: [] })),
    })),
    http.get(preview, async ({ request }) => {
      const plate = new URL(request.url).searchParams.get('plate_id');
      read(plate);
      if (plate === '1') {
        await pending;
        return HttpResponse.json({ reason: 'packed' });
      }
      return HttpResponse.json({ first: 62, later: 69, maximum: 100 });
    }),
  );
  open();
  const second = await screen.findByText('Part 2');
  fireEvent.click(checkbox());
  await waitFor(() => expect(read).toHaveBeenCalledWith('1'));
  fireEvent.click(second);
  await screen.findByText('Select one file and one plate.');
  expect(checkbox()).toBeDisabled();
  expect(checkbox()).not.toBeChecked();
  fireEvent.click(screen.getByText('Part 1'));
  expect(checkbox()).not.toBeChecked();
  fireEvent.click(checkbox());
  await screen.findByText('File 62');
  release();
  await waitFor(() => expect(submit()).toBeEnabled());
  expect(screen.queryByText(/multiple runs/)).not.toBeInTheDocument();
  expect(read.mock.calls).toEqual([['1'], ['2']]);
});

function withP1P() {
  server.use(http.get('/api/v1/printers/', () => HttpResponse.json(['A1', 'P1P'].map((model, i) => ({
    id: i + 1, name: 'Demo ' + (i + 1), model, enabled: true, is_active: true,
  })))));
}

it('requires a fresh opt-in after removing an incompatible printer', async () => {
  withP1P();
  render(<PrintModal mode="create" archiveId={1} archiveName="Sample" onClose={vi.fn()} />);
  fireEvent.click(await screen.findByText('Demo 1'));
  fireEvent.click(checkbox());
  await screen.findByText('File 65');
  fireEvent.click(screen.getByText('Demo 2'));
  expect(checkbox()).toBeDisabled();
  expect(checkbox()).not.toBeChecked();
  fireEvent.click(screen.getByText('Demo 2'));
  expect(checkbox()).toBeEnabled();
  expect(checkbox()).not.toBeChecked();
  expect(screen.queryByText('File 65')).not.toBeInTheDocument();
  fireEvent.click(checkbox());
  await screen.findByText('File 65');
});

it.each(['clear', 'reset'])('requires an explicit decision when a saved plate disappeared (%s)', async choice => {
  server.use(http.get('/api/v1/archives/:id/plates', () => HttpResponse.json({
    is_multi_plate: false, plates: [{ index: 1, name: 'Remaining' }],
  })));
  edit(true, 3);
  await screen.findByText(/original plate is no longer available/i);
  expect(submit()).toBeDisabled();
  fireEvent.submit(document.querySelector('form')!);
  expect(submissions).toHaveLength(0);
  if (choice === 'clear') {
    fireEvent.click(checkbox());
  } else {
    fireEvent.click(screen.getByRole('button', { name: 'Reset temperatures' }));
    await screen.findByText('File 65');
    expect(screen.getByRole('spinbutton', { name: /First layer/ })).toHaveValue(65);
  }
  await waitFor(() => expect(submit()).toBeEnabled());
  fireEvent.click(submit());
  await waitFor(() => expect(submissions).toHaveLength(1));
  expect(submissions[0].plate_id).toBe(1);
  expect(submissions[0].hyyz17200_bed).toEqual(choice === 'clear' ? null : { first: 65, later: 70 });
});

it('preserves saved temperatures across a temporary incompatible printer selection', async () => {
  withP1P();
  edit(true);
  await screen.findByText('File 65');
  fireEvent.click(await screen.findByText('Demo 2'));
  await screen.findByText(/This P1 model/);
  expect(submit()).toBeDisabled();
  fireEvent.click(screen.getByText('Demo 2'));
  await waitFor(() => expect(submit()).toBeEnabled());
  expect(checkbox()).toBeChecked();
  expect(screen.getByRole('spinbutton', { name: /First layer/ })).toHaveValue(75);
});

it('still clears the saved temperatures on a deliberate plate change', async () => {
  server.use(http.get('/api/v1/archives/:id/plates', () => HttpResponse.json({
    is_multi_plate: true, plates: [1, 2].map(index => ({ index, name: 'Part ' + index, objects: [], filaments: [] })),
  })));
  edit(true);
  await screen.findByText('File 65');
  fireEvent.click(await screen.findByText('Part 2'));
  expect(checkbox()).not.toBeChecked();
  expect(screen.queryByText(/original plate is no longer available/i)).not.toBeInTheDocument();
  await waitFor(() => expect(submit()).toBeEnabled());
});
