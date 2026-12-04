# FocusScope

A FocusScope manages focus for its descendants. It supports containing focus inside
the scope, restoring focus to the previously focused element on unmount, and auto
focusing children on mount. It also acts as a container for a programmatic focus
management interface that can be used to move focus forward and back in response
to user events.

## Introduction

`FocusScope` is a utility component that can be used to manage focus for its descendants.
When the `contain` prop is set, focus is contained within the scope. This is useful when
implementing overlays like modal dialogs, which should not allow focus to escape them while open.
In addition, the `restoreFocus` prop can be used to restore focus back to the previously focused
element when the focus scope unmounts, for example, back to a button which opened a dialog.
A FocusScope can also optionally auto focus the first focusable element within it on mount
when the `autoFocus` prop is set.

The `useFocusManager` hook can also be used
in combination with a FocusScope to programmatically move focus within the scope. For example,
arrow key navigation could be implemented by handling keyboard events and using a focus manager
to move focus to the next and previous elements.

## Example

A basic example of a focus scope that contains focus within it is below. Clicking the "Open"
button mounts a FocusScope, which auto focuses the first input inside it. Once open, you can
press the <Keyboard>Tab</Keyboard> key to move within the scope, but focus is contained inside. Clicking the "Close"
button unmounts the focus scope, which restores focus back to the button.

For a full example of building a modal dialog, see [useDialog](../components/Modal/useModalOverlay.md#usedialog).

```tsx
'use client';
import React from 'react';
import {FocusScope} from '@react-aria/focus';

function Example() {
  let [isOpen, setOpen] = React.useState(false);
  return (
    <>
      <button onClick={() => setOpen(true)}>Open</button>
      {isOpen &&
        <FocusScope contain restoreFocus autoFocus>
          <label htmlFor="first-input">First Input</label>
          <input id="first-input" />
          <label htmlFor="second-input">Second Input</label>
          <input id="second-input" />
          <button onClick={() => setOpen(false)}>Close</button>
        </FocusScope>
      }
    </>
  );
}
```

## Restoring focus

By default, setting `restoreFocus` restores focus to the element that was focused when the `FocusScope` mounted.
You can also pass a `ref` to restore focus to a specific element instead, or pass a function to determine
where focus should go when the scope unmounts.

### Restoring focus to a ref

Pass a React `ref` to `restoreFocus` to move focus to a specific element when the `FocusScope` unmounts.
If the ref is empty or its element is no longer in the DOM, focus falls back to the default target.

```tsx
'use client';
import React, {useRef, useState} from 'react';
import {FocusScope} from '@react-aria/focus';

function Example() {
  let [isOpen, setOpen] = useState(false);
  let inputRef = useRef<HTMLInputElement>(null);

  return (
    <div style={{display: 'flex', flexDirection: 'column', gap: 8, alignItems: 'start'}}>
      <label>
        Search <input ref={inputRef} />
      </label>
      <button onClick={() => setOpen(true)}>Open filters</button>
      {isOpen && (
        /*- begin highlight -*/
        <FocusScope contain autoFocus restoreFocus={inputRef}>
        {/*- end highlight -*/}
          <div style={{display: 'flex', gap: 8, alignItems: 'center'}}>
            <label>
              <input type="checkbox" /> In stock
            </label>
            <button onClick={() => setOpen(false)}>Apply</button>
          </div>
        </FocusScope>
      )}
    </div>
  );
}
```

### Dynamic focus restoration

Pass a function to `restoreFocus` to choose the target dynamically when the `FocusScope` unmounts.
The function receives an object with:

- `defaultTarget` — the element `FocusScope` is about to restore focus to, or `null` if it is no longer in the DOM.
- `modality` — the current interaction modality (`'keyboard'`, `'pointer'`, `'virtual'`, or `null`).

The function can return a focusable element to focus, `true` or `null` to use the default target,
or `false` to skip restoring focus.

In this example, canceling the confirmation restores focus back to the item's "Delete" button (`defaultTarget`).
Confirming removes that button from the DOM, so `defaultTarget` is `null` and focus falls back to the "Reset items" button.

```tsx
'use client';
import React, {useRef, useState} from 'react';
import {FocusScope} from '@react-aria/focus';

function Example() {
  let [items, setItems] = useState(['Draft.txt', 'Notes.txt', 'Report.txt']);
  let [pendingDelete, setPendingDelete] = useState<string | null>(null);
  let fallbackRef = useRef<HTMLButtonElement>(null);

  return (
    <div style={{display: 'flex', flexDirection: 'column', gap: 8, alignItems: 'start'}}>
      <button
        ref={fallbackRef}
        onClick={() => setItems(['Draft.txt', 'Notes.txt', 'Report.txt'])}>
        Reset items
      </button>
      <ul style={{margin: 0, padding: 0, listStyle: 'none', display: 'flex', flexDirection: 'column', gap: 4}}>
        {items.map(item => (
          <li key={item} style={{display: 'flex', gap: 8, alignItems: 'center'}}>
            <span>{item}</span>
            <button onClick={() => setPendingDelete(item)}>Delete</button>
          </li>
        ))}
      </ul>
      {pendingDelete && (
        <FocusScope
          contain
          autoFocus
          /*- begin highlight -*/
          restoreFocus={({defaultTarget}) => defaultTarget ?? fallbackRef.current}>
          {/*- end highlight -*/}
          <div style={{display: 'flex', gap: 8, alignItems: 'center', border: '1px solid gray', padding: 8}}>
            <span>Delete {pendingDelete}?</span>
            <button onClick={() => setPendingDelete(null)}>Cancel</button>
            <button
              onClick={() => {
                setItems(items => items.filter(i => i !== pendingDelete));
                setPendingDelete(null);
              }}>
              Confirm
            </button>
          </div>
        </FocusScope>
      )}
    </div>
  );
}
```

## useFocusManager Example

This example shows how to use `useFocusManager` to programmatically move focus within a
`FocusScope`. It implements a basic toolbar component, which allows using the left and
right arrow keys to move focus to the previous and next buttons. The `wrap` option is
used to make focus wrap around when it reaches the first or last button.

```tsx
'use client';
import {FocusScope} from '@react-aria/focus';
import {useFocusManager} from '@react-aria/focus';

function Toolbar(props) {
  return (
    <div role="toolbar">
      <FocusScope>
        {props.children}
      </FocusScope>
    </div>
  );
}

function ToolbarButton(props) {
  let focusManager = useFocusManager();
  let onKeyDown = (e) => {
    switch (e.key) {
      case 'ArrowRight':
        focusManager?.focusNext({wrap: true});
        break;
      case 'ArrowLeft':
        focusManager?.focusPrevious({wrap: true});
        break;
    }
  };

  return (
    <button
      onKeyDown={onKeyDown}>
      {props.children}
    </button>
  );
}

<Toolbar>
  <ToolbarButton>Cut</ToolbarButton>
  <ToolbarButton>Copy</ToolbarButton>
  <ToolbarButton>Paste</ToolbarButton>
</Toolbar>
```

## API

### FocusScope

| Name | Type | Default | Description |
|------|------|---------|-------------|
| `autoFocus` | `boolean | undefined` | — | Whether to auto focus the first focusable element in the focus scope on mount. |
| `children` | `React.ReactNode` | — | The contents of the focus scope. |
| `contain` | `boolean | undefined` | — | Whether to contain focus inside the scope, so users cannot move focus outside, for example in a modal dialog. |
| `restoreFocus` | `boolean | ((details: { modality: Modality | null; defaultTarget: FocusableElement | null; }) => boolean | FocusableElement | null) | RefObject<FocusableElement | null> | undefined` | — | Whether to restore focus back to the element that was focused when the focus scope mounted, after the focus scope unmounts. Pass a ref to restore focus to that element instead. Pass a function to choose at restore time: it receives the current interaction modality and the default target (the element that this FocusScope is about to return focus to, or `null` if there is none), and returns either an element, or a boolean, which is the same as passing `true` or `false` directly to `restoreFocus`. |

### FocusManager Interface

To get a focus manager, call the `useFocusManager` hook
from a component within the FocusScope. A focus manager supports the following methods:

## Related Types

### useFocusManager

`useFocusManager(): FocusManager | undefined`

Returns a FocusManager interface for the parent FocusScope.
A FocusManager can be used to programmatically move focus within
a FocusScope, e.g. in response to user events like keyboard navigation.
