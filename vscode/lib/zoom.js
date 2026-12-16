"use strict";
// The Factory tabs' own zoom: the softwareFactory.zoom setting as a level in percent, and the factor the framed page
// is scaled by. It applies on top of the window's zoom, which no API gives with window.zoomPerWindow on. Pure functions
// of their arguments.

const MIN = 50;
const MAX = 200;
const DEFAULT = 100;
const STEP = 10;

// The level a setting's value gives: a finite number clamped to MIN–MAX, anything else DEFAULT.
function level(value) {
  if (typeof value !== "number" || !Number.isFinite(value)) return DEFAULT;
  return Math.min(MAX, Math.max(MIN, value));
}

// The level one step (`delta`) away from the value's, clamped.
function stepped(value, delta) {
  return level(level(value) + delta);
}

// The factor the framed page is scaled by: the level as a fraction.
function factor(value) {
  return level(value) / 100;
}

function statusMessage(n) {
  return "Factory zoom: " + Math.round(n) + "%";
}

module.exports = { MIN, MAX, DEFAULT, STEP, level, stepped, factor, statusMessage };
