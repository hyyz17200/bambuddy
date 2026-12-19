import { describe, expect, it } from 'vitest';
import type { PrintQueueItem } from '../../api/client';
import { expandHyyz17200PrinterQueues, hyyz17200PrinterQueuesPath } from '../../hyyz17200/printerQueues';

const job = (id: number, printer_id: number | null = null) => ({ id, printer_id }) as PrintQueueItem;

describe('hyyz17200 printer queues', () => {
  it('puts each printer\'s list back together, in its order', () => {
    const anyA1 = job(1);
    const pinned = job(2, 7);
    const queues = expandHyyz17200PrinterQueues({
      items: [anyA1, pinned],
      lists: { '7': [1, 2], '8': [1], '9': [] },
    });
    expect([...queues.keys()]).toEqual([7, 8, 9]);
    expect(queues.get(7)).toEqual([anyA1, pinned]);
    expect(queues.get(8)).toEqual([anyA1]);
    expect(queues.get(9)).toEqual([]);
    // The job shared by two printers is one object
    expect(queues.get(7)?.[0]).toBe(queues.get(8)?.[0]);
  });

  it('leaves out an id with no job', () => {
    expect(expandHyyz17200PrinterQueues({ items: [job(1)], lists: { '3': [5, 1] } }).get(3)).toEqual([job(1)]);
  });

  it('asks the fork route', () => {
    expect(hyyz17200PrinterQueuesPath([1, 2], 'pending,printing')).toBe(
      '/hyyz17200/bulk/printer-queues?ids=1,2&status=pending%2Cprinting',
    );
  });
});
