// Time formatting helpers for the transport UI.

import { ENGLISH_TEXTS, fill, type PlayerTexts } from "./texts";

export function formatTime(totalSeconds: number): string {
  let value = totalSeconds;
  if (!Number.isFinite(value) || value < 0) {
    value = 0;
  }
  const whole = Math.floor(value);
  const hours = Math.floor(whole / 3600);
  const minutes = Math.floor((whole % 3600) / 60);
  const seconds = whole % 60;
  const ss = String(seconds).padStart(2, "0");
  if (hours > 0) {
    return `${hours}:${String(minutes).padStart(2, "0")}:${ss}`;
  }
  return `${minutes}:${ss}`;
}

// A spoken, screen-reader-friendly rendering used for the range `aria-valuetext`.
export function spokenTime(totalSeconds: number, texts: PlayerTexts = ENGLISH_TEXTS): string {
  let value = totalSeconds;
  if (!Number.isFinite(value) || value < 0) {
    value = 0;
  }
  const whole = Math.floor(value);
  const hours = Math.floor(whole / 3600);
  const minutes = Math.floor((whole % 3600) / 60);
  const seconds = whole % 60;
  const parts: string[] = [];
  if (hours > 0) {
    parts.push(hours === 1 ? texts.oneHour : fill(texts.hours, { count: hours }));
  }
  if (minutes > 0) {
    parts.push(minutes === 1 ? texts.oneMinute : fill(texts.minutes, { count: minutes }));
  }
  parts.push(seconds === 1 ? texts.oneSecond : fill(texts.seconds, { count: seconds }));
  return parts.join(" ");
}
