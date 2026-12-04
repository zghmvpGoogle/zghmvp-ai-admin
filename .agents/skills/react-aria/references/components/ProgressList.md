# ProgressList

A ProgressList displays the steps of a multi-step process and indicates which of the steps the
user has completed.

## Vanilla CSS example

```tsx
import {ProgressList, ProgressListItem} from 'vanilla-starter/ProgressList';

<ProgressList aria-label="Checkout" selectedKey="payment">
  <ProgressListItem id="cart">Cart</ProgressListItem>
  <ProgressListItem id="shipping">Shipping</ProgressListItem>
  <ProgressListItem id="payment">Payment</ProgressListItem>
  <ProgressListItem id="review">Review</ProgressListItem>
</ProgressList>
```

### ProgressList.tsx

```tsx
'use client';
import {
  ProgressList as RACProgressList,
  type ProgressListProps,
  ProgressListItem as RACProgressListItem,
  type ProgressListItemProps as RACProgressListItemProps,
  ProgressListItemContent
} from 'react-aria-components/ProgressList';
import {Check} from 'lucide-react';
import {type ReactNode} from 'react';
import './ProgressList.css';

export function ProgressList<T>(props: ProgressListProps<T>) {
  return <RACProgressList {...props} />;
}

export interface ProgressListItemProps extends Omit<RACProgressListItemProps, 'children'> {
  children?: ReactNode;
}

export function ProgressListItem({children, ...props}: ProgressListItemProps) {
  return (
    <RACProgressListItem {...props}>
      {({isCompleted, stepNumber}) => (
        <ProgressListItemContent>
          <span className="marker" aria-hidden>
            {isCompleted ? <Check size={14} /> : stepNumber}
          </span>
          <span className="label">{children}</span>
        </ProgressListItemContent>
      )}
    </RACProgressListItem>
  );
}

```

### ProgressList.css

```css
@import './theme.css';

.react-aria-ProgressList {
  display: flex;
  max-width: 100%;
  margin: 0;
  padding: 0;
  list-style: none;
  font: var(--font-size) system-ui;
  color: var(--text-color);
}

.react-aria-ProgressListItem {
  /* Steps share the available width equally, with a preferred width of 96px. */
  flex: 1;
  width: calc(var(--spacing) * 24);

  &[data-current] .marker,
  &[data-completed] .marker {
    background: var(--highlight-background);
    border-color: var(--highlight-background);
    color: var(--highlight-foreground);
    forced-color-adjust: none;
  }

  &[data-current] {
    font-weight: 600;
  }

  &:first-child .react-aria-ProgressListItemContent::before,
  &:last-child .react-aria-ProgressListItemContent::after {
    display: none;
  }

  /* Highlight the line between two steps that are both completed or current. */
  &:is([data-current], [data-completed]) {
    &:has(+ :is([data-current], [data-completed])) .react-aria-ProgressListItemContent::after,
    & + :is([data-current], [data-completed]) .react-aria-ProgressListItemContent::before {
      border-color: var(--highlight-background);
    }
  }
}

.react-aria-ProgressListItemContent {
  /* The marker sits between two connector lines, with the label below. */
  display: grid;
  grid-template-columns: 1fr auto 1fr;
  grid-template-areas:
    'before marker after'
    'label label label';
  align-items: center;
  gap: var(--spacing-2);
  text-align: center;

  .marker {
    grid-area: marker;
    display: flex;
    align-items: center;
    justify-content: center;
    width: var(--spacing-6);
    height: var(--spacing-6);
    box-sizing: border-box;
    border: 1px solid var(--border-color);
    border-radius: 50%;
    font-size: var(--font-size-sm);
  }

  .label {
    grid-area: label;
    padding-inline: var(--spacing-1);
  }

  /* Connector lines. Each step draws its half of the line to each neighbor,
     so the lines connect the markers even when steps have different widths. */
  &::before,
  &::after {
    content: '';
    border-top: 1px solid var(--border-color);
  }

  &::before {
    grid-area: before;
  }

  &::after {
    grid-area: after;
  }
}

```

## Tailwind example

```tsx
import {ProgressList, ProgressListItem} from 'tailwind-starter/ProgressList';

<ProgressList aria-label="Checkout" selectedKey="payment">
  <ProgressListItem id="cart">Cart</ProgressListItem>
  <ProgressListItem id="shipping">Shipping</ProgressListItem>
  <ProgressListItem id="payment">Payment</ProgressListItem>
  <ProgressListItem id="review">Review</ProgressListItem>
</ProgressList>
```

### ProgressList.tsx

```tsx
'use client';
import {Check} from 'lucide-react';
import React from 'react';
import {
  ProgressList as AriaProgressList,
  ProgressListItem as AriaProgressListItem,
  ProgressListItemContent as AriaProgressListItemContent,
  type ProgressListItemProps as AriaProgressListItemProps,
  type ProgressListProps
} from 'react-aria-components/ProgressList';
import {twMerge} from 'tailwind-merge';
import {tv} from 'tailwind-variants';
import {composeTailwindRenderProps} from './utils';

export function ProgressList<T>(props: ProgressListProps<T>) {
  return (
    <AriaProgressList
      {...props}
      className={twMerge(
        'flex max-w-full m-0 p-0 list-none font-sans text-sm text-neutral-800 dark:text-neutral-200',
        props.className
      )}
    />
  );
}

export interface ProgressListItemProps extends Omit<AriaProgressListItemProps, 'children'> {
  children?: React.ReactNode;
}

const contentStyles = tv({
  base: [
    // The marker sits between two connector lines, with the label below.
    'grid grid-cols-[1fr_auto_1fr] items-center gap-2 text-center',
    // Each step draws its half of the line to each neighbor, so the lines connect the markers even when steps have different widths.
    'before:col-start-1 before:row-start-1 before:border-t before:border-neutral-400 forced-colors:before:border-[ButtonBorder] [:first-child>&]:before:hidden',
    'after:col-start-3 after:row-start-1 after:border-t after:border-neutral-400 forced-colors:after:border-[ButtonBorder] [:last-child>&]:after:hidden',
    // Highlight the line between two steps that are both completed or current.
    '[:is([data-current],[data-completed])+:is([data-current],[data-completed])>&]:before:border-blue-600 forced-colors:[:is([data-current],[data-completed])+:is([data-current],[data-completed])>&]:before:border-[Highlight]',
    '[:is([data-current],[data-completed]):has(+:is([data-current],[data-completed]))>&]:after:border-blue-600 forced-colors:[:is([data-current],[data-completed]):has(+:is([data-current],[data-completed]))>&]:after:border-[Highlight]'
  ].join(' ')
});

const markerStyles = tv({
  base: 'col-start-2 row-start-1 flex items-center justify-center size-6 box-border rounded-full border text-xs',
  variants: {
    isUpcoming: {
      true: 'border-neutral-400',
      false:
        'border-transparent bg-blue-600 text-white forced-color-adjust-none forced-colors:bg-[Highlight] forced-colors:text-[HighlightText]'
    }
  }
});

export function ProgressListItem({children, ...props}: ProgressListItemProps) {
  return (
    <AriaProgressListItem
      {...props}
      className={composeTailwindRenderProps(props.className, 'w-24 flex-1 current:font-semibold')}>
      {({isCurrent, isCompleted, stepNumber}) => (
        <AriaProgressListItemContent className={contentStyles()}>
          <span className={markerStyles({isUpcoming: !isCurrent && !isCompleted})} aria-hidden>
            {isCompleted ? <Check className="size-3.5" /> : stepNumber}
          </span>
          <span className="col-span-full row-start-2 px-1">{children}</span>
        </AriaProgressListItemContent>
      )}
    </AriaProgressListItem>
  );
}

```

<InlineAlert variant="notice">
  <Heading>ProgressList vs. Wizard</Heading>
  <Content>Use a `ProgressList` to show the user's progress through steps. Use a [Wizard](./Wizard.md) if any of the steps need to be interactive.</Content>
</InlineAlert>

## Content

`ProgressList` follows the [Collection Components API](../guides/collections.md?component=ProgressList), accepting both static and dynamic collections. This example shows a dynamic collection, passing a list of objects to the `items` prop, and a function to render the children.

```tsx
import {ProgressList, ProgressListItem} from 'vanilla-starter/ProgressList';

let steps = [
  {id: 'account', label: 'Account'},
  {id: 'profile', label: 'Profile'},
  {id: 'settings', label: 'Settings'},
  {id: 'confirm', label: 'Confirm'}
];

<ProgressList
  aria-label="Sign up"
  /*- begin highlight -*/
  items={steps}
  /*- end highlight -*/
  selectedKey="profile">
  {step => <ProgressListItem>{step.label}</ProgressListItem>}
</ProgressList>
```

<InlineAlert variant="notice">
  <Heading>Accessibility</Heading>
  <Content>Provide an `aria-label` or `aria-labelledby` that describes the process, such as "Checkout". Each step announces whether it is completed, current, or not completed, and the current step is marked with `aria-current="step"`.</Content>
</InlineAlert>

## Current step

Use the `selectedKey` prop to set the current step. The current step is marked with `aria-current="step"`, and the steps before it are marked as completed. Use the `data-current` and `data-completed` attributes to style them.

```tsx
import {ProgressList, ProgressListItem} from 'vanilla-starter/ProgressList';
import {Button} from 'vanilla-starter/Button';
import {useState} from 'react';

let steps = [
  {id: 'cart', label: 'Cart'},
  {id: 'shipping', label: 'Shipping'},
  {id: 'payment', label: 'Payment'},
  {id: 'review', label: 'Review'}
];

function Example() {
  let [index, setIndex] = useState(1);

  return (
    <div style={{display: 'flex', flexDirection: 'column', alignItems: 'start', gap: 16, maxWidth: '100%'}}>
      <ProgressList
        aria-label="Checkout"
        items={steps}
        /*- begin highlight -*/
        selectedKey={steps[index].id}>
        {/*- end highlight -*/}
        {step => <ProgressListItem>{step.label}</ProgressListItem>}
      </ProgressList>
      <div style={{display: 'flex', gap: 8}}>
        <Button onPress={() => setIndex(Math.max(0, index - 1))}>Back</Button>
        <Button onPress={() => setIndex(Math.min(steps.length - 1, index + 1))}>Next</Button>
      </div>
    </div>
  );
}
```

## API

```tsx
<ProgressList>
  <ProgressListItem>
    <ProgressListItemContent />
  </ProgressListItem>
</ProgressList>
```

### ProgressList

| Name | Type | Default | Description |
|------|------|---------|-------------|
| `aria-describedby` | `string | undefined` | — | Identifies the element (or elements) that describes the object. |
| `aria-details` | `string | undefined` | — | Identifies the element (or elements) that provide a detailed, extended description for the object. |
| `aria-label` | `string | undefined` | — | Defines a string value that labels the current element. |
| `aria-labelledby` | `string | undefined` | — | Identifies the element (or elements) that labels the current element. |
| `children` | `((item: T) => React.ReactNode) | React.ReactNode` | — | The contents of the collection. |
| `className` | `string | undefined` | 'react-aria-ProgressList' | The CSS [className](https://developer.mozilla.org/en-US/docs/Web/API/Element/className) for the element. |
| `dependencies` | `readonly any[] | undefined` | — | Values that should invalidate the item cache when using dynamic collections. |
| `dir` | `string | undefined` | — |  |
| `hidden` | `boolean | undefined` | — |  |
| `inert` | `boolean | undefined` | — |  |
| `items` | `Iterable<T> | undefined` | — | Item objects in the collection. |
| `lang` | `string | undefined` | — |  |
| `onAnimationEnd` | `React.AnimationEventHandler<HTMLOListElement> | undefined` | — |  |
| `onAnimationEndCapture` | `React.AnimationEventHandler<HTMLOListElement> | undefined` | — |  |
| `onAnimationIteration` | `React.AnimationEventHandler<HTMLOListElement> | undefined` | — |  |
| `onAnimationIterationCapture` | `React.AnimationEventHandler<HTMLOListElement> | undefined` | — |  |
| `onAnimationStart` | `React.AnimationEventHandler<HTMLOListElement> | undefined` | — |  |
| `onAnimationStartCapture` | `React.AnimationEventHandler<HTMLOListElement> | undefined` | — |  |
| `onAuxClick` | `React.MouseEventHandler<HTMLOListElement> | undefined` | — |  |
| `onAuxClickCapture` | `React.MouseEventHandler<HTMLOListElement> | undefined` | — |  |
| `onClick` | `React.MouseEventHandler<HTMLOListElement> | undefined` | — |  |
| `onClickCapture` | `React.MouseEventHandler<HTMLOListElement> | undefined` | — |  |
| `onContextMenu` | `React.MouseEventHandler<HTMLOListElement> | undefined` | — |  |
| `onContextMenuCapture` | `React.MouseEventHandler<HTMLOListElement> | undefined` | — |  |
| `onDoubleClick` | `React.MouseEventHandler<HTMLOListElement> | undefined` | — |  |
| `onDoubleClickCapture` | `React.MouseEventHandler<HTMLOListElement> | undefined` | — |  |
| `onGotPointerCapture` | `React.PointerEventHandler<HTMLOListElement> | undefined` | — |  |
| `onGotPointerCaptureCapture` | `React.PointerEventHandler<HTMLOListElement> | undefined` | — |  |
| `onLostPointerCapture` | `React.PointerEventHandler<HTMLOListElement> | undefined` | — |  |
| `onLostPointerCaptureCapture` | `React.PointerEventHandler<HTMLOListElement> | undefined` | — |  |
| `onMouseDown` | `React.MouseEventHandler<HTMLOListElement> | undefined` | — |  |
| `onMouseDownCapture` | `React.MouseEventHandler<HTMLOListElement> | undefined` | — |  |
| `onMouseEnter` | `React.MouseEventHandler<HTMLOListElement> | undefined` | — |  |
| `onMouseLeave` | `React.MouseEventHandler<HTMLOListElement> | undefined` | — |  |
| `onMouseMove` | `React.MouseEventHandler<HTMLOListElement> | undefined` | — |  |
| `onMouseMoveCapture` | `React.MouseEventHandler<HTMLOListElement> | undefined` | — |  |
| `onMouseOut` | `React.MouseEventHandler<HTMLOListElement> | undefined` | — |  |
| `onMouseOutCapture` | `React.MouseEventHandler<HTMLOListElement> | undefined` | — |  |
| `onMouseOver` | `React.MouseEventHandler<HTMLOListElement> | undefined` | — |  |
| `onMouseOverCapture` | `React.MouseEventHandler<HTMLOListElement> | undefined` | — |  |
| `onMouseUp` | `React.MouseEventHandler<HTMLOListElement> | undefined` | — |  |
| `onMouseUpCapture` | `React.MouseEventHandler<HTMLOListElement> | undefined` | — |  |
| `onPointerCancel` | `React.PointerEventHandler<HTMLOListElement> | undefined` | — |  |
| `onPointerCancelCapture` | `React.PointerEventHandler<HTMLOListElement> | undefined` | — |  |
| `onPointerDown` | `React.PointerEventHandler<HTMLOListElement> | undefined` | — |  |
| `onPointerDownCapture` | `React.PointerEventHandler<HTMLOListElement> | undefined` | — |  |
| `onPointerEnter` | `React.PointerEventHandler<HTMLOListElement> | undefined` | — |  |
| `onPointerLeave` | `React.PointerEventHandler<HTMLOListElement> | undefined` | — |  |
| `onPointerMove` | `React.PointerEventHandler<HTMLOListElement> | undefined` | — |  |
| `onPointerMoveCapture` | `React.PointerEventHandler<HTMLOListElement> | undefined` | — |  |
| `onPointerOut` | `React.PointerEventHandler<HTMLOListElement> | undefined` | — |  |
| `onPointerOutCapture` | `React.PointerEventHandler<HTMLOListElement> | undefined` | — |  |
| `onPointerOver` | `React.PointerEventHandler<HTMLOListElement> | undefined` | — |  |
| `onPointerOverCapture` | `React.PointerEventHandler<HTMLOListElement> | undefined` | — |  |
| `onPointerUp` | `React.PointerEventHandler<HTMLOListElement> | undefined` | — |  |
| `onPointerUpCapture` | `React.PointerEventHandler<HTMLOListElement> | undefined` | — |  |
| `onScroll` | `React.UIEventHandler<HTMLOListElement> | undefined` | — |  |
| `onScrollCapture` | `React.UIEventHandler<HTMLOListElement> | undefined` | — |  |
| `onTouchCancel` | `React.TouchEventHandler<HTMLOListElement> | undefined` | — |  |
| `onTouchCancelCapture` | `React.TouchEventHandler<HTMLOListElement> | undefined` | — |  |
| `onTouchEnd` | `React.TouchEventHandler<HTMLOListElement> | undefined` | — |  |
| `onTouchEndCapture` | `React.TouchEventHandler<HTMLOListElement> | undefined` | — |  |
| `onTouchMove` | `React.TouchEventHandler<HTMLOListElement> | undefined` | — |  |
| `onTouchMoveCapture` | `React.TouchEventHandler<HTMLOListElement> | undefined` | — |  |
| `onTouchStart` | `React.TouchEventHandler<HTMLOListElement> | undefined` | — |  |
| `onTouchStartCapture` | `React.TouchEventHandler<HTMLOListElement> | undefined` | — |  |
| `onTransitionCancel` | `React.TransitionEventHandler<HTMLOListElement> | undefined` | — |  |
| `onTransitionCancelCapture` | `React.TransitionEventHandler<HTMLOListElement> | undefined` | — |  |
| `onTransitionEnd` | `React.TransitionEventHandler<HTMLOListElement> | undefined` | — |  |
| `onTransitionEndCapture` | `React.TransitionEventHandler<HTMLOListElement> | undefined` | — |  |
| `onTransitionRun` | `React.TransitionEventHandler<HTMLOListElement> | undefined` | — |  |
| `onTransitionRunCapture` | `React.TransitionEventHandler<HTMLOListElement> | undefined` | — |  |
| `onTransitionStart` | `React.TransitionEventHandler<HTMLOListElement> | undefined` | — |  |
| `onTransitionStartCapture` | `React.TransitionEventHandler<HTMLOListElement> | undefined` | — |  |
| `onWheel` | `React.WheelEventHandler<HTMLOListElement> | undefined` | — |  |
| `onWheelCapture` | `React.WheelEventHandler<HTMLOListElement> | undefined` | — |  |
| `render` | `DOMRenderFunction<"ol", undefined> | undefined` | — | Overrides the default DOM element with a custom render function. This allows rendering existing components with built-in styles and behaviors such as router links, animation libraries, and pre-styled components. Requirements: - You must render the expected element type (e.g. if `<button>` is expected, you cannot render an   `<a>`). - Only a single root DOM element can be rendered (no fragments). - You must pass through props and ref to the underlying DOM element, merging with your own prop   as appropriate. |
| `selectedKey` | `Key` | — | The `id` of the currently selected `ProgressListItem`. Steps before it in the collection are marked as completed, and steps after it are marked as not completed. |
| `slot` | `string | null | undefined` | — | A slot name for the component. Slots allow the component to receive props from a parent component. An explicit `null` value indicates that the local props completely override all props received from a parent. |
| `style` | `React.CSSProperties | undefined` | — | The inline [style](https://developer.mozilla.org/en-US/docs/Web/API/HTMLElement/style) for the element. |
| `suppressHydrationWarning` | `boolean | undefined` | — | A React-only flag that suppresses the warning React normally logs when an element's server-rendered content doesn't match the client render during hydration. See [React docs](https://react.dev/reference/react-dom/client/hydrateRoot#suppressing-unavoidable-hydration-mismatch-errors). |
| `translate` | `"no" | "yes" | undefined` | — |  |

### ProgressListItem

| Name | Type | Default | Description |
|------|------|---------|-------------|
| `aria-describedby` | `string | undefined` | — | Identifies the element (or elements) that describes the object. |
| `aria-details` | `string | undefined` | — | Identifies the element (or elements) that provide a detailed, extended description for the object. |
| `aria-label` | `string | undefined` | — | Defines a string value that labels the current element. |
| `aria-labelledby` | `string | undefined` | — | Identifies the element (or elements) that labels the current element. |
| `children` | `ChildrenOrFunction<ProgressListItemRenderProps>` | — | The children of the component. A function may be provided to alter the children based on component state. |
| `className` | `ClassNameOrFunction<ProgressListItemRenderProps> | undefined` | 'react-aria-ProgressListItem' | The CSS [className](https://developer.mozilla.org/en-US/docs/Web/API/Element/className) for the element. A function may be provided to compute the class based on component state. |
| `dir` | `string | undefined` | — |  |
| `hidden` | `boolean | undefined` | — |  |
| `id` | `Key | undefined` | — | A unique id for the step, which is compared against the `selectedKey` of the `ProgressList`. |
| `inert` | `boolean | undefined` | — |  |
| `lang` | `string | undefined` | — |  |
| `onAnimationEnd` | `React.AnimationEventHandler<HTMLLIElement> | undefined` | — |  |
| `onAnimationEndCapture` | `React.AnimationEventHandler<HTMLLIElement> | undefined` | — |  |
| `onAnimationIteration` | `React.AnimationEventHandler<HTMLLIElement> | undefined` | — |  |
| `onAnimationIterationCapture` | `React.AnimationEventHandler<HTMLLIElement> | undefined` | — |  |
| `onAnimationStart` | `React.AnimationEventHandler<HTMLLIElement> | undefined` | — |  |
| `onAnimationStartCapture` | `React.AnimationEventHandler<HTMLLIElement> | undefined` | — |  |
| `onAuxClick` | `React.MouseEventHandler<HTMLLIElement> | undefined` | — |  |
| `onAuxClickCapture` | `React.MouseEventHandler<HTMLLIElement> | undefined` | — |  |
| `onClick` | `React.MouseEventHandler<HTMLLIElement> | undefined` | — |  |
| `onClickCapture` | `React.MouseEventHandler<HTMLLIElement> | undefined` | — |  |
| `onContextMenu` | `React.MouseEventHandler<HTMLLIElement> | undefined` | — |  |
| `onContextMenuCapture` | `React.MouseEventHandler<HTMLLIElement> | undefined` | — |  |
| `onDoubleClick` | `React.MouseEventHandler<HTMLLIElement> | undefined` | — |  |
| `onDoubleClickCapture` | `React.MouseEventHandler<HTMLLIElement> | undefined` | — |  |
| `onGotPointerCapture` | `React.PointerEventHandler<HTMLLIElement> | undefined` | — |  |
| `onGotPointerCaptureCapture` | `React.PointerEventHandler<HTMLLIElement> | undefined` | — |  |
| `onLostPointerCapture` | `React.PointerEventHandler<HTMLLIElement> | undefined` | — |  |
| `onLostPointerCaptureCapture` | `React.PointerEventHandler<HTMLLIElement> | undefined` | — |  |
| `onMouseDown` | `React.MouseEventHandler<HTMLLIElement> | undefined` | — |  |
| `onMouseDownCapture` | `React.MouseEventHandler<HTMLLIElement> | undefined` | — |  |
| `onMouseEnter` | `React.MouseEventHandler<HTMLLIElement> | undefined` | — |  |
| `onMouseLeave` | `React.MouseEventHandler<HTMLLIElement> | undefined` | — |  |
| `onMouseMove` | `React.MouseEventHandler<HTMLLIElement> | undefined` | — |  |
| `onMouseMoveCapture` | `React.MouseEventHandler<HTMLLIElement> | undefined` | — |  |
| `onMouseOut` | `React.MouseEventHandler<HTMLLIElement> | undefined` | — |  |
| `onMouseOutCapture` | `React.MouseEventHandler<HTMLLIElement> | undefined` | — |  |
| `onMouseOver` | `React.MouseEventHandler<HTMLLIElement> | undefined` | — |  |
| `onMouseOverCapture` | `React.MouseEventHandler<HTMLLIElement> | undefined` | — |  |
| `onMouseUp` | `React.MouseEventHandler<HTMLLIElement> | undefined` | — |  |
| `onMouseUpCapture` | `React.MouseEventHandler<HTMLLIElement> | undefined` | — |  |
| `onPointerCancel` | `React.PointerEventHandler<HTMLLIElement> | undefined` | — |  |
| `onPointerCancelCapture` | `React.PointerEventHandler<HTMLLIElement> | undefined` | — |  |
| `onPointerDown` | `React.PointerEventHandler<HTMLLIElement> | undefined` | — |  |
| `onPointerDownCapture` | `React.PointerEventHandler<HTMLLIElement> | undefined` | — |  |
| `onPointerEnter` | `React.PointerEventHandler<HTMLLIElement> | undefined` | — |  |
| `onPointerLeave` | `React.PointerEventHandler<HTMLLIElement> | undefined` | — |  |
| `onPointerMove` | `React.PointerEventHandler<HTMLLIElement> | undefined` | — |  |
| `onPointerMoveCapture` | `React.PointerEventHandler<HTMLLIElement> | undefined` | — |  |
| `onPointerOut` | `React.PointerEventHandler<HTMLLIElement> | undefined` | — |  |
| `onPointerOutCapture` | `React.PointerEventHandler<HTMLLIElement> | undefined` | — |  |
| `onPointerOver` | `React.PointerEventHandler<HTMLLIElement> | undefined` | — |  |
| `onPointerOverCapture` | `React.PointerEventHandler<HTMLLIElement> | undefined` | — |  |
| `onPointerUp` | `React.PointerEventHandler<HTMLLIElement> | undefined` | — |  |
| `onPointerUpCapture` | `React.PointerEventHandler<HTMLLIElement> | undefined` | — |  |
| `onScroll` | `React.UIEventHandler<HTMLLIElement> | undefined` | — |  |
| `onScrollCapture` | `React.UIEventHandler<HTMLLIElement> | undefined` | — |  |
| `onTouchCancel` | `React.TouchEventHandler<HTMLLIElement> | undefined` | — |  |
| `onTouchCancelCapture` | `React.TouchEventHandler<HTMLLIElement> | undefined` | — |  |
| `onTouchEnd` | `React.TouchEventHandler<HTMLLIElement> | undefined` | — |  |
| `onTouchEndCapture` | `React.TouchEventHandler<HTMLLIElement> | undefined` | — |  |
| `onTouchMove` | `React.TouchEventHandler<HTMLLIElement> | undefined` | — |  |
| `onTouchMoveCapture` | `React.TouchEventHandler<HTMLLIElement> | undefined` | — |  |
| `onTouchStart` | `React.TouchEventHandler<HTMLLIElement> | undefined` | — |  |
| `onTouchStartCapture` | `React.TouchEventHandler<HTMLLIElement> | undefined` | — |  |
| `onTransitionCancel` | `React.TransitionEventHandler<HTMLLIElement> | undefined` | — |  |
| `onTransitionCancelCapture` | `React.TransitionEventHandler<HTMLLIElement> | undefined` | — |  |
| `onTransitionEnd` | `React.TransitionEventHandler<HTMLLIElement> | undefined` | — |  |
| `onTransitionEndCapture` | `React.TransitionEventHandler<HTMLLIElement> | undefined` | — |  |
| `onTransitionRun` | `React.TransitionEventHandler<HTMLLIElement> | undefined` | — |  |
| `onTransitionRunCapture` | `React.TransitionEventHandler<HTMLLIElement> | undefined` | — |  |
| `onTransitionStart` | `React.TransitionEventHandler<HTMLLIElement> | undefined` | — |  |
| `onTransitionStartCapture` | `React.TransitionEventHandler<HTMLLIElement> | undefined` | — |  |
| `onWheel` | `React.WheelEventHandler<HTMLLIElement> | undefined` | — |  |
| `onWheelCapture` | `React.WheelEventHandler<HTMLLIElement> | undefined` | — |  |
| `render` | `DOMRenderFunction<"li", ProgressListItemRenderProps> | undefined` | — | Overrides the default DOM element with a custom render function. This allows rendering existing components with built-in styles and behaviors such as router links, animation libraries, and pre-styled components. Requirements: - You must render the expected element type (e.g. if `<button>` is expected, you cannot render an   `<a>`). - Only a single root DOM element can be rendered (no fragments). - You must pass through props and ref to the underlying DOM element, merging with your own prop   as appropriate. |
| `style` | `StyleOrFunction<ProgressListItemRenderProps> | undefined` | — | The inline [style](https://developer.mozilla.org/en-US/docs/Web/API/HTMLElement/style) for the element. A function may be provided to compute the style based on component state. |
| `suppressHydrationWarning` | `boolean | undefined` | — | A React-only flag that suppresses the warning React normally logs when an element's server-rendered content doesn't match the client render during hydration. See [React docs](https://react.dev/reference/react-dom/client/hydrateRoot#suppressing-unavoidable-hydration-mismatch-errors). |
| `translate` | `"no" | "yes" | undefined` | — |  |

### ProgressListItemContent

| Name | Type | Default | Description |
|------|------|---------|-------------|
| `aria-describedby` | `string | undefined` | — | Identifies the element (or elements) that describes the object. |
| `aria-details` | `string | undefined` | — | Identifies the element (or elements) that provide a detailed, extended description for the object. |
| `aria-label` | `string | undefined` | — | Defines a string value that labels the current element. |
| `aria-labelledby` | `string | undefined` | — | Identifies the element (or elements) that labels the current element. |
| `children` | `React.ReactNode` | — | The children of the component. |
| `className` | `string | undefined` | — | The CSS [className](https://developer.mozilla.org/en-US/docs/Web/API/Element/className) for the element. |
| `dir` | `string | undefined` | — |  |
| `hidden` | `boolean | undefined` | — |  |
| `id` | `string | undefined` | — | The element's unique identifier. See [MDN](https://developer.mozilla.org/en-US/docs/Web/HTML/Global_attributes/id). |
| `inert` | `boolean | undefined` | — |  |
| `lang` | `string | undefined` | — |  |
| `onAnimationEnd` | `React.AnimationEventHandler<HTMLDivElement> | undefined` | — |  |
| `onAnimationEndCapture` | `React.AnimationEventHandler<HTMLDivElement> | undefined` | — |  |
| `onAnimationIteration` | `React.AnimationEventHandler<HTMLDivElement> | undefined` | — |  |
| `onAnimationIterationCapture` | `React.AnimationEventHandler<HTMLDivElement> | undefined` | — |  |
| `onAnimationStart` | `React.AnimationEventHandler<HTMLDivElement> | undefined` | — |  |
| `onAnimationStartCapture` | `React.AnimationEventHandler<HTMLDivElement> | undefined` | — |  |
| `onAuxClick` | `React.MouseEventHandler<HTMLDivElement> | undefined` | — |  |
| `onAuxClickCapture` | `React.MouseEventHandler<HTMLDivElement> | undefined` | — |  |
| `onClick` | `React.MouseEventHandler<HTMLDivElement> | undefined` | — |  |
| `onClickCapture` | `React.MouseEventHandler<HTMLDivElement> | undefined` | — |  |
| `onContextMenu` | `React.MouseEventHandler<HTMLDivElement> | undefined` | — |  |
| `onContextMenuCapture` | `React.MouseEventHandler<HTMLDivElement> | undefined` | — |  |
| `onDoubleClick` | `React.MouseEventHandler<HTMLDivElement> | undefined` | — |  |
| `onDoubleClickCapture` | `React.MouseEventHandler<HTMLDivElement> | undefined` | — |  |
| `onGotPointerCapture` | `React.PointerEventHandler<HTMLDivElement> | undefined` | — |  |
| `onGotPointerCaptureCapture` | `React.PointerEventHandler<HTMLDivElement> | undefined` | — |  |
| `onLostPointerCapture` | `React.PointerEventHandler<HTMLDivElement> | undefined` | — |  |
| `onLostPointerCaptureCapture` | `React.PointerEventHandler<HTMLDivElement> | undefined` | — |  |
| `onMouseDown` | `React.MouseEventHandler<HTMLDivElement> | undefined` | — |  |
| `onMouseDownCapture` | `React.MouseEventHandler<HTMLDivElement> | undefined` | — |  |
| `onMouseEnter` | `React.MouseEventHandler<HTMLDivElement> | undefined` | — |  |
| `onMouseLeave` | `React.MouseEventHandler<HTMLDivElement> | undefined` | — |  |
| `onMouseMove` | `React.MouseEventHandler<HTMLDivElement> | undefined` | — |  |
| `onMouseMoveCapture` | `React.MouseEventHandler<HTMLDivElement> | undefined` | — |  |
| `onMouseOut` | `React.MouseEventHandler<HTMLDivElement> | undefined` | — |  |
| `onMouseOutCapture` | `React.MouseEventHandler<HTMLDivElement> | undefined` | — |  |
| `onMouseOver` | `React.MouseEventHandler<HTMLDivElement> | undefined` | — |  |
| `onMouseOverCapture` | `React.MouseEventHandler<HTMLDivElement> | undefined` | — |  |
| `onMouseUp` | `React.MouseEventHandler<HTMLDivElement> | undefined` | — |  |
| `onMouseUpCapture` | `React.MouseEventHandler<HTMLDivElement> | undefined` | — |  |
| `onPointerCancel` | `React.PointerEventHandler<HTMLDivElement> | undefined` | — |  |
| `onPointerCancelCapture` | `React.PointerEventHandler<HTMLDivElement> | undefined` | — |  |
| `onPointerDown` | `React.PointerEventHandler<HTMLDivElement> | undefined` | — |  |
| `onPointerDownCapture` | `React.PointerEventHandler<HTMLDivElement> | undefined` | — |  |
| `onPointerEnter` | `React.PointerEventHandler<HTMLDivElement> | undefined` | — |  |
| `onPointerLeave` | `React.PointerEventHandler<HTMLDivElement> | undefined` | — |  |
| `onPointerMove` | `React.PointerEventHandler<HTMLDivElement> | undefined` | — |  |
| `onPointerMoveCapture` | `React.PointerEventHandler<HTMLDivElement> | undefined` | — |  |
| `onPointerOut` | `React.PointerEventHandler<HTMLDivElement> | undefined` | — |  |
| `onPointerOutCapture` | `React.PointerEventHandler<HTMLDivElement> | undefined` | — |  |
| `onPointerOver` | `React.PointerEventHandler<HTMLDivElement> | undefined` | — |  |
| `onPointerOverCapture` | `React.PointerEventHandler<HTMLDivElement> | undefined` | — |  |
| `onPointerUp` | `React.PointerEventHandler<HTMLDivElement> | undefined` | — |  |
| `onPointerUpCapture` | `React.PointerEventHandler<HTMLDivElement> | undefined` | — |  |
| `onScroll` | `React.UIEventHandler<HTMLDivElement> | undefined` | — |  |
| `onScrollCapture` | `React.UIEventHandler<HTMLDivElement> | undefined` | — |  |
| `onTouchCancel` | `React.TouchEventHandler<HTMLDivElement> | undefined` | — |  |
| `onTouchCancelCapture` | `React.TouchEventHandler<HTMLDivElement> | undefined` | — |  |
| `onTouchEnd` | `React.TouchEventHandler<HTMLDivElement> | undefined` | — |  |
| `onTouchEndCapture` | `React.TouchEventHandler<HTMLDivElement> | undefined` | — |  |
| `onTouchMove` | `React.TouchEventHandler<HTMLDivElement> | undefined` | — |  |
| `onTouchMoveCapture` | `React.TouchEventHandler<HTMLDivElement> | undefined` | — |  |
| `onTouchStart` | `React.TouchEventHandler<HTMLDivElement> | undefined` | — |  |
| `onTouchStartCapture` | `React.TouchEventHandler<HTMLDivElement> | undefined` | — |  |
| `onTransitionCancel` | `React.TransitionEventHandler<HTMLDivElement> | undefined` | — |  |
| `onTransitionCancelCapture` | `React.TransitionEventHandler<HTMLDivElement> | undefined` | — |  |
| `onTransitionEnd` | `React.TransitionEventHandler<HTMLDivElement> | undefined` | — |  |
| `onTransitionEndCapture` | `React.TransitionEventHandler<HTMLDivElement> | undefined` | — |  |
| `onTransitionRun` | `React.TransitionEventHandler<HTMLDivElement> | undefined` | — |  |
| `onTransitionRunCapture` | `React.TransitionEventHandler<HTMLDivElement> | undefined` | — |  |
| `onTransitionStart` | `React.TransitionEventHandler<HTMLDivElement> | undefined` | — |  |
| `onTransitionStartCapture` | `React.TransitionEventHandler<HTMLDivElement> | undefined` | — |  |
| `onWheel` | `React.WheelEventHandler<HTMLDivElement> | undefined` | — |  |
| `onWheelCapture` | `React.WheelEventHandler<HTMLDivElement> | undefined` | — |  |
| `render` | `DOMRenderFunction<"div", undefined> | undefined` | — | Overrides the default DOM element with a custom render function. This allows rendering existing components with built-in styles and behaviors such as router links, animation libraries, and pre-styled components. Requirements: - You must render the expected element type (e.g. if `<button>` is expected, you cannot render an   `<a>`). - Only a single root DOM element can be rendered (no fragments). - You must pass through props and ref to the underlying DOM element, merging with your own prop   as appropriate. |
| `style` | `React.CSSProperties | undefined` | — | The inline [style](https://developer.mozilla.org/en-US/docs/Web/API/HTMLElement/style) for the element. |
| `suppressHydrationWarning` | `boolean | undefined` | — | A React-only flag that suppresses the warning React normally logs when an element's server-rendered content doesn't match the client render during hydration. See [React docs](https://react.dev/reference/react-dom/client/hydrateRoot#suppressing-unavoidable-hydration-mismatch-errors). |
| `translate` | `"no" | "yes" | undefined` | — |  |
