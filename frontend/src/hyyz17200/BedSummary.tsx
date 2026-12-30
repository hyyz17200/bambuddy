import { useTranslation } from 'react-i18next';
import type { BedRecord } from './BedOverride';

export function BedSummary({ bed }: { bed: BedRecord }) {
  const { t } = useTranslation(undefined, { keyPrefix: 'hyyz17200.bed' });
  const pair = (a: number, b: number | null) => b == null ? a : a + '/' + b;
  return <span className="text-xs font-medium">{t('label')} {pair(bed.original_first, bed.original_later)} → {pair(bed.first, bed.later)} °C</span>;
}
