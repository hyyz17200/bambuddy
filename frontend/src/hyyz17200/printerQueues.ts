// The printer cards' queues with each job once (hyyz17200).
//
// Upstream's GET /bulk/printer-queues repeats an "Any <model>" job in full
// under every printer of the model: 320 waiting A1 jobs on 97 A1s came to
// 49.6 MB, fetched every 30 seconds by each open printers page. The fork's
// route sends the jobs once and each printer's list as ids; this puts the
// lists back together, so the cards get what upstream's route gave them.
import type { PrintQueueItem } from '../api/client';

export interface Hyyz17200PrinterQueues {
  items: PrintQueueItem[];
  lists: Record<string, number[]>;
}

export function hyyz17200PrinterQueuesPath(ids: number[], status: string): string {
  return `/hyyz17200/bulk/printer-queues?ids=${ids.join(',')}&status=${encodeURIComponent(status)}`;
}

export function expandHyyz17200PrinterQueues(response: Hyyz17200PrinterQueues): Map<number, PrintQueueItem[]> {
  const jobs = new Map(response.items.map((item) => [item.id, item]));
  return new Map(
    Object.entries(response.lists).map(([printerId, ids]) => [
      Number(printerId),
      ids.flatMap((id) => {
        const job = jobs.get(id);
        return job ? [job] : [];
      }),
    ]),
  );
}
