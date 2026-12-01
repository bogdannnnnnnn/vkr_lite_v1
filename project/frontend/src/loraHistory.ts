export type LoRaPoint = {
  received_at: number;
  session: string;
  seq: number;
  rms_g: number[] | null;
  sensor_ok: boolean;
  features_valid: boolean;
  break_before?: boolean;
  gap_reason?: string | null;
};

export function uniqueLoRaPoints(rows: LoRaPoint[]): LoRaPoint[] {
  const seen = new Set<string>();
  return rows
    .filter((p) => Number.isFinite(p.received_at) && typeof p.session === "string" && Number.isInteger(p.seq))
    .slice()
    .sort((a, b) => a.received_at - b.received_at)
    .filter((p) => {
      const key = `${p.session}:${p.seq}`;
      if (seen.has(key)) return false;
      seen.add(key);
      return true;
    });
}

export function validLoRaRms(p: LoRaPoint): boolean {
  return !!p.sensor_ok && !!p.features_valid && Array.isArray(p.rms_g) &&
    p.rms_g.length === 3 && p.rms_g.every((v) => Number.isFinite(v) && v >= 0);
}

export function makeLoRaSeries(points: LoRaPoint[]) {
  const rows = uniqueLoRaPoints(points);
  return ["X", "Y", "Z"].map((name, axis) => ({
    name,
    data: rows.flatMap((p, index) => {
      const time = p.received_at * 1000;
      const previous = rows[index - 1];
      const separated = previous && (p.break_before ||
        p.session !== previous.session || p.seq !== previous.seq + 1 ||
        p.received_at - previous.received_at > 180);
      const value = validLoRaRms(p) ? p.rms_g![axis] : null;
      // Nulls only split lines; every visible marker remains one real packet.
      return separated ? [[time, null], [time, value]] : [[time, value]];
    }),
  }));
}
