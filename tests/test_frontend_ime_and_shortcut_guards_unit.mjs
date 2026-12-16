import { describe, it } from 'node:test';
import assert from 'node:assert/strict';
import { decide } from '../frontend/src/adv/shortcuts.js';

describe('frontend IME and shortcut guards', () => {
  describe('CJK IME composition guards', () => {
    it('suppresses Enter, Space, letters, Escape, F8, and Ctrl+K when event.isComposing is true', () => {
      const events = [
        { type: 'keydown', key: 'Enter', isComposing: true },
        { type: 'keydown', key: ' ', isComposing: true },
        { type: 'keydown', key: 'a', isComposing: true },
        { type: 'keydown', key: 'Escape', isComposing: true },
        { type: 'keydown', key: 'F8', isComposing: true },
        { type: 'keydown', key: 'k', ctrlKey: true, isComposing: true },
      ];
      for (const event of events) {
        assert.equal(decide(event, {}), null, `expected null for ${event.key} with isComposing`);
      }
    });

    it('suppresses Enter, Space, letters, and Escape when event.keyCode === 229', () => {
      const events = [
        { type: 'keydown', key: 'Enter', keyCode: 229 },
        { type: 'keydown', key: ' ', keyCode: 229 },
        { type: 'keydown', key: 'a', keyCode: 229 },
        { type: 'keydown', key: 'Escape', keyCode: 229 },
      ];
      for (const event of events) {
        assert.equal(decide(event, {}), null, `expected null for ${event.key} with keyCode 229`);
      }
    });

    it('suppresses shortcuts when context.composing is true', () => {
      assert.equal(decide({ type: 'keydown', key: 'Enter' }, { composing: true }), null);
      assert.equal(decide({ type: 'keydown', key: 'a' }, { composing: true }), null);
      assert.equal(decide({ type: 'keydown', key: 'Escape' }, { composing: true }), null);
    });
  });

  describe('global shortcut suppression when inputs are active', () => {
    it('suppresses Enter, Space, letter shortcuts, and F6/F7/F9 when inInput is true', () => {
      const suppressedKeys = ['Enter', ' ', 'a', 'f', 'r', 'h', 'x', 'F6', 'F7', 'F9'];
      for (const key of suppressedKeys) {
        assert.equal(
          decide({ type: 'keydown', key }, { inInput: true }),
          null,
          `expected null for ${key} when inInput is true`,
        );
        assert.equal(
          decide({ type: 'keydown', key }, { playerInput: true }),
          null,
          `expected null for ${key} when playerInput is true`,
        );
      }
    });

    it('still allows F8 (settings) and Ctrl+K (new_session) when inInput is true outside composition', () => {
      assert.equal(decide({ type: 'keydown', key: 'F8' }, { inInput: true }), 'settings');
      assert.equal(decide({ type: 'keydown', key: 'k', ctrlKey: true }, { inInput: true }), 'new_session');
    });
  });

  describe('global shortcut suppression when modals/overlays are open', () => {
    it('suppresses advance, letter shortcuts, function keys, and Ctrl hold when overlayOpen is true', () => {
      const suppressed = [
        { type: 'keydown', key: 'Enter' },
        { type: 'keydown', key: ' ' },
        { type: 'keydown', key: 'a' },
        { type: 'keydown', key: 'f' },
        { type: 'keydown', key: 'F6' },
        { type: 'keydown', key: 'F7' },
        { type: 'keydown', key: 'F8' },
        { type: 'keydown', key: 'F9' },
        { type: 'keydown', key: 'Control' },
      ];
      for (const event of suppressed) {
        assert.equal(
          decide(event, { overlayOpen: true }),
          null,
          `expected null for ${event.key} when overlayOpen is true`,
        );
      }
    });

    it('maps Escape to close_overlay and swallows Ctrl+K when overlayOpen is true', () => {
      assert.equal(decide({ type: 'keydown', key: 'Escape' }, { overlayOpen: true }), 'close_overlay');

      let prevented = false;
      const ctrlK = { type: 'keydown', key: 'k', ctrlKey: true, preventDefault() { prevented = true; } };
      assert.equal(decide(ctrlK, { overlayOpen: true }), null);
      assert.equal(prevented, true);
    });
  });
});
