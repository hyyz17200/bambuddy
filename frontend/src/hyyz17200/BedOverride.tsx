import { useQuery } from '@tanstack/react-query';
import { useState } from 'react';
import { Thermometer } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { hyyz17200Request } from './request';

export type BedValues = { first: number; later: number | null };
export type BedRecord = BedValues & { original_first: number; original_later: number | null };
type Reading = (BedValues & { maximum: number }) | { reason: string };

function modelKey(model: string) {
  return model.trim().toUpperCase().replace(/^BAMBU LAB /, '').replace(/[ -]/g, '');
}

function bedLimit(model: string) {
  if (['A1MINI', 'A1M', 'A12', 'N1', 'A04'].includes(model)) return 80;
  return ['P2S', 'N7', 'H2D', 'H2S', 'H2C', 'X1C', 'X1CARBON', 'X1E', 'BLP001', 'C13', 'O1D', 'O1S', 'O1C', 'O1C2'].includes(model) ? 110 : 100;
}

export function useBedOverride(archive: number | undefined, library: number | undefined, plate: number | null,
  multiple: boolean, targets: string[], singlePlate: boolean, saved?: BedRecord | null, missingPlateId?: number) {
  const { t } = useTranslation(undefined, { keyPrefix: 'hyyz17200.bed' });
  const params = new URLSearchParams(archive ? { archive_id: String(archive) } : { library_file_id: String(library) });
  const sourceKey = params.toString();
  if (plate) params.set('plate_id', String(plate));
  const key = multiple ? 'multiple' : params.toString();
  const models = targets.filter(Boolean).map(modelKey);
  const blocked = multiple ? 'multiple' : models.some(m => m === 'C11' || (m.startsWith('P1') && m !== 'P1S')) ? 'p1' : '';
  const [draft, setDraft] = useState({
    key, enabled: !!saved, missing: false, values: saved as BedValues | null | undefined, attempt: 0,
  });
  // The sole plate's index can arrive after an unnumbered job has opened.
  // An automatic fallback for a deleted plate needs an explicit decision.
  if (key !== draft.key) {
    const missing = draft.missing || (!!saved && draft.enabled && missingPlateId != null
      && draft.key === sourceKey + '&plate_id=' + missingPlateId);
    setDraft(singlePlate && draft.key === sourceKey ? { ...draft, key }
      : { key, enabled: missing, missing, values: null, attempt: draft.attempt + 1 });
  }
  const query = useQuery<Reading>({
    queryKey: ['hyyz17200-bed', key, draft.attempt],
    queryFn: async ({ signal }) => (await hyyz17200Request('/bed-override?' + key, { signal })).json(),
    enabled: draft.enabled && !draft.missing && !blocked && draft.key === key,
    retry: false,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
    gcTime: 0,
  });
  const original = query.data && 'first' in query.data ? query.data : null;
  const failure = query.data && 'reason' in query.data ? query.data.reason : !query.isPending && !original ? 'format' : '';
  const reason = draft.missing ? 'missingPlate' : blocked || failure || (draft.enabled && !original ? 'loading' : '');
  if (key === draft.key && draft.enabled && !saved && (blocked || failure)) {
    setDraft({ ...draft, enabled: false, values: null });
  }
  const checked = draft.enabled;
  const toggle = (enabled: boolean) => setDraft({ key, enabled, missing: false, values: null, attempt: draft.attempt + 1 });
  const values = draft.values ?? original;
  const max = models.length ? Math.min(...models.map(bedLimit)) : original?.maximum ?? 100;
  const invalid = checked && (!!reason || !values || [values.first, values.later].some(
    v => v != null && (!Number.isInteger(v) || v < 30 || v > max),
  ));
  const panel = (
    <div className="space-y-2 text-sm">
      <label className="flex items-center gap-2 text-bambu-gray">
        <input type="checkbox" checked={checked} disabled={!!blocked && !checked}
          className="rounded border-bambu-dark-tertiary bg-bambu-dark text-bambu-green focus:ring-bambu-green disabled:opacity-50"
          onChange={e => toggle(e.target.checked)} />
        <span className="flex items-center gap-1"><Thermometer className="w-3.5 h-3.5" />{t('title')}</span>
      </label>
      {reason && <p className="pl-6 text-xs text-bambu-gray" role={checked && reason !== 'loading' ? 'alert' : 'status'}>
        {t(reason, { defaultValue: t('structure') })}
        {draft.missing ? (
          <button type="button" className="ml-1 text-bambu-green underline" disabled={!!blocked}
            onClick={() => toggle(true)}>{t('reset')}</button>
        ) : checked && reason !== 'loading' && t('clearSaved')}
      </p>}
      {checked && values && (['first', 'later'] as const).map(field => {
        const value = values[field];
        return <label key={field} className="flex gap-2 items-center pl-6">
          <span className="min-w-12">{t(field)}</span>
          <input type="number" min={30} max={max} step={1} disabled={!!reason || original?.[field] == null}
            value={value == null || Number.isNaN(value) ? '' : value}
            className="w-20 rounded border px-2 py-1 bg-transparent disabled:opacity-60"
            onChange={e => setDraft({ ...draft, values: { ...values, [field]: e.target.valueAsNumber } })} />
          °C
          {original && <span className="text-xs text-bambu-gray">
            {original[field] == null ? t('single') : t('original') + ' ' + original[field]}
          </span>}
        </label>;
      })}
      {invalid && !reason && <p role="alert" className="pl-6 text-red-500">{t('range', { max })}</p>}
    </div>
  );
  const payload = checked && values ? { first: values.first, later: values.later } : saved ? null : undefined;
  return { panel, invalid, payload };
}
