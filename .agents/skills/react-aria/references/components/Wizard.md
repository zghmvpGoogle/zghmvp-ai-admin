# Wizard

A Wizard guides users through a multi-step process one step at a time, and allows them to
navigate between the steps they have reached.

## Vanilla CSS example

```tsx
import type {Key} from 'react-aria-components/Wizard';
import {Wizard, WizardStepList, WizardStep, WizardPanels, WizardPanel} from 'vanilla-starter/Wizard';
import {Button} from 'vanilla-starter/Button';
import {Form} from 'vanilla-starter/Form';
import {NameField, EmailField, Summary} from './ProjectFields';
import {useState} from 'react';

function Example(props) {
  let [step, setStep] = useState<Key>('details');
  let [name, setName] = useState('');
  let [email, setEmail] = useState('');
  // Next focuses the new step's content. Back restores focus to the Back button if enabled.
  let [focusTarget, setFocusTarget] = useState<'content' | 'back' | null>(null);

  function advanceToStep(key: Key) {
    setStep(key);
    setFocusTarget('content');
  }

  return (
    /*- begin highlight -*/
    <Wizard
      selectedKey={step}
      onSelectionChange={key => {
        setStep(key);
        setFocusTarget(null);
      }} {...props}>
      <WizardStepList aria-label="Create project">
        <WizardStep id="details">Details</WizardStep>
        <WizardStep id="members">Members</WizardStep>
        <WizardStep id="review">Review</WizardStep>
      </WizardStepList>
      {/*- end highlight -*/}
      <WizardPanels>
        <WizardPanel id="details">
          <Form action={formData => {
            setName(formData.get('name') as string);
            advanceToStep('members');
          }}>
            <NameField defaultValue={name} />
            <div className="wizard-buttons">
              <Button slot="previous" type="button" variant="secondary">Back</Button>
              <Button type="submit">Next</Button>
            </div>
          </Form>
        </WizardPanel>
        <WizardPanel id="members">
          <Form action={formData => {
            setEmail(formData.get('email') as string);
            advanceToStep('review');
          }}>
            <EmailField defaultValue={email} autoFocus={focusTarget === 'content'} />
            <div className="wizard-buttons">
              <Button slot="previous" type="button" variant="secondary" autoFocus={focusTarget === 'back'}>Back</Button>
              <Button type="submit">Next</Button>
            </div>
          </Form>
        </WizardPanel>
        <WizardPanel id="review">
          <Form action={() => alert(`Created ${name}!\nEmail: ${email}`)}>
            <Summary name={name} email={email} />
            <div className="wizard-buttons">
              <Button slot="previous" type="button" variant="secondary" onPress={() => setFocusTarget('back')}>Back</Button>
              <Button type="submit" autoFocus={focusTarget === 'content'}>Create project</Button>
            </div>
          </Form>
        </WizardPanel>
      </WizardPanels>
    </Wizard>
  );
}
```

### Wizard.tsx

```tsx
'use client';
import {
  Wizard as RACWizard,
  WizardPanel as RACWizardPanel,
  type WizardPanelProps,
  WizardPanels as RACWizardPanels,
  type WizardPanelsProps,
  type WizardProps,
  WizardStep as RACWizardStep,
  WizardStepList as RACWizardStepList,
  type WizardStepListProps,
  type WizardStepProps
} from 'react-aria-components/Wizard';
import {composeRenderProps} from 'react-aria-components/composeRenderProps';
import {Check} from 'lucide-react';
import {Button} from './Button';
import './Wizard.css';

export function Wizard(props: WizardProps) {
  return <RACWizard {...props} />;
}

export function WizardStepList<T extends object>(props: WizardStepListProps<T>) {
  return <RACWizardStepList {...props} />;
}

export function WizardStep(props: WizardStepProps) {
  return (
    <RACWizardStep {...props}>
      {composeRenderProps(props.children, (children, {isCompleted, stepNumber}) => (
        <>
          {/* The step already announces whether it is completed, so the marker is hidden. */}
          <span className="marker" aria-hidden>
            {isCompleted ? <Check size={14} /> : stepNumber}
          </span>
          <span className="label">{children}</span>
        </>
      ))}
    </RACWizardStep>
  );
}

export function WizardPanels<T extends object>(props: WizardPanelsProps<T>) {
  return <RACWizardPanels {...props} />;
}

export function WizardPanel(props: WizardPanelProps) {
  return <RACWizardPanel {...props} />;
}

// Back and Next buttons that move between steps, skipping disabled steps. They can render anywhere
// inside the <Wizard>, and are disabled when there is no previous or next step.
export function WizardButtons() {
  return (
    <div className="wizard-buttons">
      <Button slot="previous" variant="secondary">
        Back
      </Button>
      <Button slot="next">Next</Button>
    </div>
  );
}

```

### Wizard.css

```css
@import './theme.css';

.react-aria-Wizard {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-4);
  width: calc(var(--spacing) * 100);
  max-width: 100%;
  font: var(--font-size) system-ui;
  color: var(--text-color);
}

.react-aria-WizardStepList {
  display: flex;
}

.react-aria-WizardStep {
  flex: 1;
  /* The marker sits between two connector lines, with the label below. */
  display: grid;
  grid-template-columns: 1fr auto 1fr;
  grid-template-areas:
    'before marker after'
    'label label label';
  align-items: center;
  gap: var(--spacing-2);
  text-align: center;
  outline: none;
  cursor: default;
  -webkit-tap-highlight-color: transparent;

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
    padding-inline: calc(var(--spacing) / 2);
    overflow: hidden;
    text-overflow: ellipsis;
  }

  &[data-selected] .marker,
  &[data-completed] .marker {
    background: var(--highlight-background);
    border-color: var(--highlight-background);
    color: var(--highlight-foreground);
    forced-color-adjust: none;
  }

  &[data-selected] {
    font-weight: 600;
  }

  &[data-hovered] {
    color: var(--text-color-hover);
  }

  /* Steps the user hasn't reached yet. */
  &[data-disabled] {
    color: var(--text-color-disabled);
  }

  &[data-focus-visible] .marker {
    outline: 2px solid var(--focus-ring-color);
    outline-offset: 2px;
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

  &:first-child::before,
  &:last-child::after {
    display: none;
  }

  /* Highlight the line between two steps that are both selected or completed. */
  &:is([data-selected], [data-completed]) {
    &:has(+ :is([data-selected], [data-completed]))::after,
    & + :is([data-selected], [data-completed])::before {
      border-color: var(--highlight-background);
    }
  }
}

.react-aria-WizardPanel {
  padding: var(--spacing-3);
  border-radius: var(--radius);
  outline: none;

  &[data-focus-visible] {
    outline: 2px solid var(--focus-ring-color);
  }
}

.wizard-buttons {
  display: flex;
  justify-content: space-between;
}

```

### ProjectFields.tsx

```tsx
'use client';
import {isValidEmail, isValidName} from './projectValidation';
import {TextField} from 'vanilla-starter/TextField';

// Reserve space for the error message so the buttons below don't move when it appears.
const fieldStyle = {minBlockSize: 'calc(var(--spacing) * 20)'};

interface FieldProps {
  value?: string;
  defaultValue?: string;
  onChange?: (value: string) => void;
  autoFocus?: boolean;
}

export function NameField(props: FieldProps) {
  return (
    <TextField
      {...props}
      name="name"
      label="Name"
      isRequired
      style={fieldStyle}
      validate={name => (isValidName(name) ? null : 'Enter a name for the project.')}
    />
  );
}

export function EmailField(props: FieldProps) {
  return (
    <TextField
      {...props}
      name="email"
      label="Email"
      description="Invite someone to work on the project with you."
      isRequired
      style={fieldStyle}
      validate={email => (isValidEmail(email) ? null : 'Enter a valid email address.')}
    />
  );
}

interface SummaryProps {
  name: string;
  email: string;
}

export function Summary({name, email}: SummaryProps) {
  return (
    <dl
      style={{
        display: 'grid',
        gridTemplateColumns: 'auto 1fr',
        gap: 'var(--spacing-2) var(--spacing-4)',
        margin: 0,
        overflowWrap: 'anywhere'
      }}>
      <dt>Name</dt>
      <dd style={{margin: 0}}>{name || 'None'}</dd>
      <dt>Member</dt>
      <dd style={{margin: 0}}>{email || 'None'}</dd>
    </dl>
  );
}

```

## Tailwind example

```tsx
import type {Key} from 'react-aria-components/Wizard';
import {Wizard, WizardStepList, WizardStep, WizardPanels, WizardPanel} from 'tailwind-starter/Wizard';
import {Button} from 'tailwind-starter/Button';
import {Form} from 'tailwind-starter/Form';
import {NameField, EmailField, Summary} from './TailwindProjectFields';
import {useState} from 'react';

function Example(props) {
  let [step, setStep] = useState<Key>('details');
  let [name, setName] = useState('');
  let [email, setEmail] = useState('');
  // Next focuses the new step's content. Back restores focus to the Back button if enabled.
  let [focusTarget, setFocusTarget] = useState<'content' | 'back' | null>(null);

  function advanceToStep(key: Key) {
    setStep(key);
    setFocusTarget('content');
  }

  return (
    /*- begin highlight -*/
    <Wizard
      selectedKey={step}
      onSelectionChange={key => {
        setStep(key);
        setFocusTarget(null);
      }} {...props}>
      <WizardStepList aria-label="Create project">
        <WizardStep id="details">Details</WizardStep>
        <WizardStep id="members">Members</WizardStep>
        <WizardStep id="review">Review</WizardStep>
      </WizardStepList>
      {/*- end highlight -*/}
      <WizardPanels>
        <WizardPanel id="details">
          <Form action={formData => {
            setName(formData.get('name') as string);
            advanceToStep('members');
          }}>
            <NameField defaultValue={name} />
            <div className="flex justify-between">
              <Button slot="previous" type="button" variant="secondary">Back</Button>
              <Button type="submit">Next</Button>
            </div>
          </Form>
        </WizardPanel>
        <WizardPanel id="members">
          <Form action={formData => {
            setEmail(formData.get('email') as string);
            advanceToStep('review');
          }}>
            <EmailField defaultValue={email} autoFocus={focusTarget === 'content'} />
            <div className="flex justify-between">
              <Button slot="previous" type="button" variant="secondary" autoFocus={focusTarget === 'back'}>Back</Button>
              <Button type="submit">Next</Button>
            </div>
          </Form>
        </WizardPanel>
        <WizardPanel id="review">
          <Form action={() => alert(`Created ${name}!\nEmail: ${email}`)}>
            <Summary name={name} email={email} />
            <div className="flex justify-between">
              <Button slot="previous" type="button" variant="secondary" onPress={() => setFocusTarget('back')}>Back</Button>
              <Button type="submit" autoFocus={focusTarget === 'content'}>Create project</Button>
            </div>
          </Form>
        </WizardPanel>
      </WizardPanels>
    </Wizard>
  );
}
```

### Wizard.tsx

```tsx
'use client';
import {Check} from 'lucide-react';
import React from 'react';
import {composeRenderProps} from 'react-aria-components/composeRenderProps';
import {
  Wizard as AriaWizard,
  WizardPanel as AriaWizardPanel,
  type WizardPanelProps,
  WizardPanels as AriaWizardPanels,
  type WizardPanelsProps,
  type WizardProps,
  WizardStep as AriaWizardStep,
  WizardStepList as AriaWizardStepList,
  type WizardStepListProps,
  type WizardStepProps
} from 'react-aria-components/Wizard';
import {tv} from 'tailwind-variants';
import {Button} from './Button';
import {composeTailwindRenderProps, focusRing} from './utils';

export function Wizard(props: WizardProps) {
  return (
    <AriaWizard
      {...props}
      className={composeTailwindRenderProps(
        props.className,
        'flex flex-col gap-4 w-100 max-w-full font-sans text-sm'
      )}
    />
  );
}

export function WizardStepList<T extends object>(props: WizardStepListProps<T>) {
  return (
    <AriaWizardStepList
      {...props}
      className={composeTailwindRenderProps(props.className, 'flex')}
    />
  );
}

const stepStyles = tv({
  base: [
    // The marker sits between two connector lines, with the label below.
    'group/wizard-step grid flex-1 grid-cols-[1fr_auto_1fr] items-center gap-2 text-center text-neutral-800 dark:text-neutral-200 cursor-default outline-0 [-webkit-tap-highlight-color:transparent] selected:font-semibold',
    'disabled:text-neutral-600 dark:disabled:text-neutral-400 forced-colors:disabled:text-[GrayText] hover:text-neutral-950 dark:hover:text-white',
    // Each step draws its half of the line to each neighbor, so the lines connect the markers even when steps have different widths.
    'before:col-start-1 before:row-start-1 before:border-t before:border-neutral-400 forced-colors:before:border-[ButtonBorder] first:before:hidden',
    'after:col-start-3 after:row-start-1 after:border-t after:border-neutral-400 forced-colors:after:border-[ButtonBorder] last:after:hidden',
    // Highlight the line between two steps that are both selected or completed.
    '[:is([data-selected],[data-completed])+&:is([data-selected],[data-completed])]:before:border-blue-600 forced-colors:[:is([data-selected],[data-completed])+&:is([data-selected],[data-completed])]:before:border-[Highlight]',
    '[&:is([data-selected],[data-completed]):has(+:is([data-selected],[data-completed]))]:after:border-blue-600 forced-colors:[&:is([data-selected],[data-completed]):has(+:is([data-selected],[data-completed]))]:after:border-[Highlight]'
  ].join(' ')
});

const markerStyles = tv({
  extend: focusRing,
  base: 'col-start-2 row-start-1 flex items-center justify-center size-6 box-border rounded-full border text-xs',
  variants: {
    isUpcoming: {
      true: 'border-neutral-500 dark:border-neutral-400',
      false:
        'border-transparent bg-blue-600 text-white forced-color-adjust-none forced-colors:bg-[Highlight] forced-colors:text-[HighlightText]'
    }
  }
});

export function WizardStep(props: WizardStepProps) {
  return (
    <AriaWizardStep
      {...props}
      className={composeTailwindRenderProps(props.className, stepStyles())}>
      {composeRenderProps(
        props.children,
        (children, {isSelected, isCompleted, isFocusVisible, stepNumber}) => (
          <>
            {/* The step already announces whether it is completed, so the marker is hidden. */}
            <span
              className={markerStyles({isUpcoming: !isSelected && !isCompleted, isFocusVisible})}
              aria-hidden>
              {isCompleted ? <Check className="size-3.5" /> : stepNumber}
            </span>
            <span className="col-span-full row-start-2 px-0.5 overflow-hidden text-ellipsis group-hover/wizard-step:underline">
              {children}
            </span>
          </>
        )
      )}
    </AriaWizardStep>
  );
}

export function WizardPanels<T extends object>(props: WizardPanelsProps<T>) {
  return <AriaWizardPanels {...props} />;
}

const panelStyles = tv({
  extend: focusRing,
  base: 'box-border p-4 text-sm text-neutral-900 dark:text-neutral-100'
});

export function WizardPanel(props: WizardPanelProps) {
  return (
    <AriaWizardPanel
      {...props}
      className={composeRenderProps(props.className, (className, renderProps) =>
        panelStyles({...renderProps, className})
      )}
    />
  );
}

// Back and Next buttons that move between steps, skipping disabled steps. They can render anywhere
// inside the <Wizard>, and are disabled when there is no previous or next step.
export function WizardButtons() {
  return (
    <div className="flex justify-between">
      <Button slot="previous" variant="secondary">
        Back
      </Button>
      <Button slot="next">Next</Button>
    </div>
  );
}

```

### TailwindProjectFields.tsx

```tsx
'use client';
import {isValidEmail, isValidName} from './projectValidation';
import {TextField} from 'tailwind-starter/TextField';

// Reserve space for the error message so the buttons below don't move when it appears.
const fieldClassName = 'pb-5 data-invalid:pb-0';

interface FieldProps {
  value?: string;
  defaultValue?: string;
  onChange?: (value: string) => void;
  autoFocus?: boolean;
}

export function NameField(props: FieldProps) {
  return (
    <TextField
      {...props}
      name="name"
      label="Name"
      isRequired
      className={fieldClassName}
      validate={name => (isValidName(name) ? null : 'Enter a name for the project.')}
    />
  );
}

export function EmailField(props: FieldProps) {
  return (
    <TextField
      {...props}
      name="email"
      label="Email"
      description="Invite someone to work on the project with you."
      isRequired
      className={fieldClassName}
      validate={email => (isValidEmail(email) ? null : 'Enter a valid email address.')}
    />
  );
}

interface SummaryProps {
  name: string;
  email: string;
}

export function Summary({name, email}: SummaryProps) {
  return (
    <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-2 m-0 wrap-anywhere">
      <dt>Name</dt>
      <dd className="m-0">{name || 'None'}</dd>
      <dt>Member</dt>
      <dd className="m-0">{email || 'None'}</dd>
    </dl>
  );
}

```

<InlineAlert variant="notice">
  <Heading>Wizard vs. ProgressList</Heading>
  <Content>Use a `Wizard` if any of the steps need to be interactive. Otherwise, use a [ProgressList](./ProgressList.md) to show the user's progress through steps.</Content>
</InlineAlert>

## Content

`WizardStepList` and `WizardPanels` follow the [Collection Components API](../guides/collections.md), accepting both static and dynamic collections. This example shows a dynamic collection, passing a list of objects to the `items` prop, and a function to render the children.

```tsx
import {Wizard, WizardStepList, WizardStep, WizardPanels, WizardPanel, WizardButtons} from 'vanilla-starter/Wizard';

let steps = [
  {id: 'account', label: 'Account', content: 'Choose a username and password.'},
  {id: 'profile', label: 'Profile', content: 'Add a photo and a short bio.'},
  {id: 'settings', label: 'Settings', content: 'Choose which notifications you receive.'},
  {id: 'confirm', label: 'Confirm', content: 'Check your details, then create your account.'}
];

<Wizard>
  <WizardStepList
    aria-label="Sign up"
    /*- begin highlight -*/
    items={steps}>
    {/*- end highlight -*/}
    {step => <WizardStep>{step.label}</WizardStep>}
  </WizardStepList>
  <WizardPanels
    /*- begin highlight -*/
    items={steps}>
    {/*- end highlight -*/}
    {step => <WizardPanel>{step.content}</WizardPanel>}
  </WizardPanels>
  <WizardButtons />
</Wizard>
```

Buttons with `slot="previous"` and `slot="next"` move to the previous and next steps, skipping disabled steps.
They can be placed anywhere inside the `Wizard`, and are disabled when there is no previous or next step.

<InlineAlert variant="notice">
  <Heading>Accessibility</Heading>
  <Content>Provide an `aria-label` or `aria-labelledby` on the `WizardStepList` that describes the process, such as "Sign up". Each step announces whether it is completed, so hide visual indicators such as step numbers and checkmarks with `aria-hidden`.</Content>
</InlineAlert>

## Current step

Use the `defaultSelectedKey` or `selectedKey` prop to set the current step. The selected key corresponds to the `id` prop of a `<WizardStep>`. By default, steps before the current step are marked as completed, and steps after it are disabled. Use the `data-current` and `data-completed` attributes to style them.

```tsx
import type {Key} from 'react-aria-components/Wizard';
import {Wizard, WizardStepList, WizardStep, WizardPanels, WizardPanel, WizardButtons} from 'vanilla-starter/Wizard';
import {useState} from 'react';

function Example() {
  let [step, setStep] = useState<Key>('members');

  return (
    <div style={{maxWidth: '100%'}}>
      <Wizard
        selectedKey={step}
        onSelectionChange={setStep}
      >
        <WizardStepList aria-label="Create project">
          <WizardStep id="details">Details</WizardStep>
          <WizardStep id="members">Members</WizardStep>
          <WizardStep id="review">Review</WizardStep>
        </WizardStepList>
        <WizardPanels>
          <WizardPanel id="details">Name your project and choose who can see it.</WizardPanel>
          <WizardPanel id="members">Invite people to work on the project with you.</WizardPanel>
          <WizardPanel id="review">Check the details, then create the project.</WizardPanel>
        </WizardPanels>
        <WizardButtons />
      </Wizard>
      <p>Current step: {step}</p>
    </div>
  );
}
```

## Completed steps

Wizards can be sequential or non-sequential. Sequential wizards must be completed in order and
steps after the last completed step are disabled. Non-sequential wizards allow users to navigate to any step.

### Sequential

Set `completedKeys` to decide which steps are completed, for example once a step's fields are valid, or to restore saved progress.

```tsx
import type {Key} from 'react-aria-components/Wizard';
import {Wizard, WizardStepList, WizardStep, WizardPanels, WizardPanel} from 'vanilla-starter/Wizard';
import {Button} from 'vanilla-starter/Button';
import {NameField, EmailField, Summary} from './ProjectFields';
import {isValidName, isValidEmail} from './projectValidation';
import {useState} from 'react';

function Example() {
  let [step, setStep] = useState<Key>('details');
  let [name, setName] = useState('');
  let [email, setEmail] = useState('');
  // Only focus the field when Next changes the step.
  let [focusField, setFocusField] = useState(false);

  /*- begin highlight -*/
  // A step is completed once its field is valid, and the steps before it are completed.
  let completedKeys: Key[] = [];
  if (isValidName(name)) {
    completedKeys.push('details');
    if (isValidEmail(email)) {
      completedKeys.push('members');
    }
  }
  /*- end highlight -*/

  return (
    <Wizard
      selectedKey={step}
      onSelectionChange={key => {
        setStep(key);
        setFocusField(false);
      }}
      completedKeys={completedKeys}
    >
      <WizardStepList aria-label="Create project">
        <WizardStep id="details">Details</WizardStep>
        <WizardStep id="members">Members</WizardStep>
        <WizardStep id="review">Review</WizardStep>
      </WizardStepList>
      <WizardPanels>
        <WizardPanel id="details">
          <NameField value={name} onChange={setName} autoFocus={focusField} />
        </WizardPanel>
        <WizardPanel id="members">
          <EmailField value={email} onChange={setEmail} autoFocus={focusField} />
        </WizardPanel>
        <WizardPanel id="review">
          <Summary name={name} email={email} />
        </WizardPanel>
      </WizardPanels>
      <div className="wizard-buttons">
        <Button slot="previous" variant="secondary">Back</Button>
        {step === 'review'
          ? <Button onPress={() => alert(`Created ${name}!\nEmail: ${email}`)}>Create project</Button>
          : <Button slot="next" onPress={() => setFocusField(true)}>Next</Button>}
      </div>
    </Wizard>
  );
}
```

### Non-sequential

Set `allowsSelectingIncompleteSteps` to let users select any step, in any order.
Steps are only completed when they are in `completedKeys`, so users can see which steps still need their attention.
Users can reach the last step at any time, so check that every step is completed before submitting.

```tsx
import type {Key} from 'react-aria-components/Wizard';
import {Wizard, WizardStepList, WizardStep, WizardPanels, WizardPanel} from 'vanilla-starter/Wizard';
import {Button} from 'vanilla-starter/Button';
import {NameField, EmailField, Summary} from './ProjectFields';
import {isValidName, isValidEmail} from './projectValidation';
import {useState} from 'react';

function Example() {
  let [step, setStep] = useState<Key>('details');
  let [name, setName] = useState('');
  let [email, setEmail] = useState('');
  // Only focus the field when Save advances to the next step.
  let [focusField, setFocusField] = useState(false);

  /*- begin highlight -*/
  // Each step is completed once its field is valid, in any order.
  let completedKeys: Key[] = [];
  if (isValidName(name)) {
    completedKeys.push('details');
  }
  if (isValidEmail(email)) {
    completedKeys.push('members');
  }
  /*- end highlight -*/

  return (
    <Wizard
      selectedKey={step}
      onSelectionChange={key => {
        setStep(key);
        setFocusField(false);
      }}
      allowsSelectingIncompleteSteps
      completedKeys={completedKeys}
    >
      <WizardStepList aria-label="Create project">
        <WizardStep id="details">Details</WizardStep>
        <WizardStep id="members">Members</WizardStep>
        <WizardStep id="review">Review</WizardStep>
      </WizardStepList>
      <WizardPanels>
        <WizardPanel id="details">
          <NameField value={name} onChange={setName} autoFocus={focusField} />
        </WizardPanel>
        <WizardPanel id="members">
          <EmailField value={email} onChange={setEmail} autoFocus={focusField} />
        </WizardPanel>
        <WizardPanel id="review">
          <Summary name={name} email={email} />
        </WizardPanel>
      </WizardPanels>
      <div className="wizard-buttons">
        <Button slot="previous" variant="secondary">Back</Button>
        {step === 'review'
          ? <Button isDisabled={completedKeys.length < 2} onPress={() => alert(`Created ${name}!\nEmail: ${email}`)}>Create project</Button>
          : <Button slot="next" onPress={() => setFocusField(true)}>Next</Button>}
      </div>
    </Wizard>
  );
}
```

## API

```tsx
<Wizard>
  <WizardStepList>
    <WizardStep />
  </WizardStepList>
  <WizardPanels>
    <WizardPanel />
  </WizardPanels>
  <Button slot="previous" />
  <Button slot="next" />
</Wizard>
```

### Wizard

| Name | Type | Default | Description |
|------|------|---------|-------------|
| `allowsSelectingIncompleteSteps` | `boolean | undefined` | — | Whether every step that is not in `disabledKeys` is navigable at any time, rather than only the steps up to and including the one after the last completed step. |
| `aria-describedby` | `string | undefined` | — | Identifies the element (or elements) that describes the object. |
| `aria-details` | `string | undefined` | — | Identifies the element (or elements) that provide a detailed, extended description for the object. |
| `aria-label` | `string | undefined` | — | Defines a string value that labels the current element. |
| `aria-labelledby` | `string | undefined` | — | Identifies the element (or elements) that labels the current element. |
| `children` | `React.ReactNode` | — | The children of the component (a `WizardStepList` and optional `WizardPanels`). Buttons with `slot="previous"` and `slot="next"` move to the previous and next steps. |
| `className` | `ClassNameOrFunction<WizardRenderProps> | undefined` | 'react-aria-Wizard' | The CSS [className](https://developer.mozilla.org/en-US/docs/Web/API/Element/className) for the element. A function may be provided to compute the class based on component state. |
| `completedKeys` | `Iterable<Key> | undefined` | — | The keys of the completed steps. The application decides when a step is completed, for example, when all its fields are valid. Unless `allowsSelectingIncompleteSteps` is set, any step up to and including the step immediately following the last completed step is navigable, and the `next` button only moves to navigable steps. When omitted, the steps before the current step are considered completed. If `allowsSelectingIncompleteSteps` is set, no steps are considered completed. |
| `defaultSelectedKey` | `Key | undefined` | — | The initially selected step (uncontrolled). |
| `dir` | `string | undefined` | — |  |
| `disabledKeys` | `Iterable<Key> | undefined` | — | The item keys that are disabled. These items cannot be selected, focused, or otherwise interacted with. |
| `hidden` | `boolean | undefined` | — |  |
| `id` | `string | undefined` | — | The element's unique identifier. See [MDN](https://developer.mozilla.org/en-US/docs/Web/HTML/Global_attributes/id). |
| `inert` | `boolean | undefined` | — |  |
| `isDisabled` | `boolean | undefined` | — | Whether the wizard step list is disabled. |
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
| `onSelectionChange` | `((key: Key) => void) | undefined` | — | Handler called when the selected step changes. |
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
| `orientation` | `Orientation | undefined` | 'horizontal' | The orientation of the wizard. |
| `render` | `DOMRenderFunction<"div", WizardRenderProps> | undefined` | — | Overrides the default DOM element with a custom render function. This allows rendering existing components with built-in styles and behaviors such as router links, animation libraries, and pre-styled components. Requirements: - You must render the expected element type (e.g. if `<button>` is expected, you cannot render an   `<a>`). - Only a single root DOM element can be rendered (no fragments). - You must pass through props and ref to the underlying DOM element, merging with your own prop   as appropriate. |
| `selectedKey` | `Key | null | undefined` | — | The currently selected step (controlled). |
| `slot` | `string | null | undefined` | — | A slot name for the component. Slots allow the component to receive props from a parent component. An explicit `null` value indicates that the local props completely override all props received from a parent. |
| `style` | `StyleOrFunction<WizardRenderProps> | undefined` | — | The inline [style](https://developer.mozilla.org/en-US/docs/Web/API/HTMLElement/style) for the element. A function may be provided to compute the style based on component state. |
| `suppressHydrationWarning` | `boolean | undefined` | — | A React-only flag that suppresses the warning React normally logs when an element's server-rendered content doesn't match the client render during hydration. See [React docs](https://react.dev/reference/react-dom/client/hydrateRoot#suppressing-unavoidable-hydration-mismatch-errors). |
| `translate` | `"no" | "yes" | undefined` | — |  |

### WizardStepList

| Name | Type | Default | Description |
|------|------|---------|-------------|
| `aria-describedby` | `string | undefined` | — | Identifies the element (or elements) that describes the object. |
| `aria-details` | `string | undefined` | — | Identifies the element (or elements) that provide a detailed, extended description for the object. |
| `aria-label` | `string | undefined` | — | Defines a string value that labels the current element. |
| `aria-labelledby` | `string | undefined` | — | Identifies the element (or elements) that labels the current element. |
| `children` | `((item: T) => ReactNode) | React.ReactNode` | — | The contents of the collection. |
| `className` | `ClassNameOrFunction<WizardStepListRenderProps> | undefined` | 'react-aria-WizardStepList' | The CSS [className](https://developer.mozilla.org/en-US/docs/Web/API/Element/className) for the element. A function may be provided to compute the class based on component state. |
| `dependencies` | `readonly any[] | undefined` | — | Values that should invalidate the item cache when using dynamic collections. |
| `dir` | `string | undefined` | — |  |
| `hidden` | `boolean | undefined` | — |  |
| `inert` | `boolean | undefined` | — |  |
| `items` | `Iterable<T> | undefined` | — | Item objects in the collection. |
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
| `render` | `DOMRenderFunction<"div", WizardStepListRenderProps> | undefined` | — | Overrides the default DOM element with a custom render function. This allows rendering existing components with built-in styles and behaviors such as router links, animation libraries, and pre-styled components. Requirements: - You must render the expected element type (e.g. if `<button>` is expected, you cannot render an   `<a>`). - Only a single root DOM element can be rendered (no fragments). - You must pass through props and ref to the underlying DOM element, merging with your own prop   as appropriate. |
| `style` | `StyleOrFunction<WizardStepListRenderProps> | undefined` | — | The inline [style](https://developer.mozilla.org/en-US/docs/Web/API/HTMLElement/style) for the element. A function may be provided to compute the style based on component state. |
| `suppressHydrationWarning` | `boolean | undefined` | — | A React-only flag that suppresses the warning React normally logs when an element's server-rendered content doesn't match the client render during hydration. See [React docs](https://react.dev/reference/react-dom/client/hydrateRoot#suppressing-unavoidable-hydration-mismatch-errors). |
| `translate` | `"no" | "yes" | undefined` | — |  |

### WizardStep

| Name | Type | Default | Description |
|------|------|---------|-------------|
| `aria-describedby` | `string | undefined` | — | Identifies the element (or elements) that describes the object. |
| `aria-details` | `string | undefined` | — | Identifies the element (or elements) that provide a detailed, extended description for the object. |
| `aria-label` | `string | undefined` | — | Defines a string value that labels the current element. |
| `aria-labelledby` | `string | undefined` | — | Identifies the element (or elements) that labels the current element. |
| `children` | `ChildrenOrFunction<WizardStepRenderProps>` | — | The children of the component. A function may be provided to alter the children based on component state. |
| `className` | `ClassNameOrFunction<WizardStepRenderProps> | undefined` | 'react-aria-WizardStep' | The CSS [className](https://developer.mozilla.org/en-US/docs/Web/API/Element/className) for the element. A function may be provided to compute the class based on component state. |
| `dir` | `string | undefined` | — |  |
| `download` | `boolean | string | undefined` | — | Causes the browser to download the linked URL. A string may be provided to suggest a file name. See [MDN](https://developer.mozilla.org/en-US/docs/Web/HTML/Element/a#download). |
| `hidden` | `boolean | undefined` | — |  |
| `href` | `string | undefined` | — | A URL to link to. See [MDN](https://developer.mozilla.org/en-US/docs/Web/HTML/Element/a#href). |
| `hrefLang` | `string | undefined` | — | Hints at the human language of the linked URL. See[MDN](https://developer.mozilla.org/en-US/docs/Web/HTML/Element/a#hreflang). |
| `id` | `Key | undefined` | — | The unique id of the step. |
| `inert` | `boolean | undefined` | — |  |
| `isDisabled` | `boolean | undefined` | — | Whether the step is disabled. |
| `lang` | `string | undefined` | — |  |
| `onAnimationEnd` | `React.AnimationEventHandler<HTMLDivElement> | undefined` | — |  |
| `onAnimationEndCapture` | `React.AnimationEventHandler<HTMLDivElement> | undefined` | — |  |
| `onAnimationIteration` | `React.AnimationEventHandler<HTMLDivElement> | undefined` | — |  |
| `onAnimationIterationCapture` | `React.AnimationEventHandler<HTMLDivElement> | undefined` | — |  |
| `onAnimationStart` | `React.AnimationEventHandler<HTMLDivElement> | undefined` | — |  |
| `onAnimationStartCapture` | `React.AnimationEventHandler<HTMLDivElement> | undefined` | — |  |
| `onAuxClick` | `React.MouseEventHandler<HTMLDivElement> | undefined` | — |  |
| `onAuxClickCapture` | `React.MouseEventHandler<HTMLDivElement> | undefined` | — |  |
| `onBlur` | `((e: React.FocusEvent<Element>) => void) | undefined` | — | Handler that is called when the element loses focus. |
| `onClick` | `((e: React.MouseEvent<FocusableElement>) => void) | undefined` | — | **Not recommended – use `onPress` instead.** `onClick` is an alias for `onPress` provided for compatibility with other libraries. `onPress` provides additional event details for non-mouse interactions. |
| `onClickCapture` | `React.MouseEventHandler<HTMLDivElement> | undefined` | — |  |
| `onContextMenu` | `React.MouseEventHandler<HTMLDivElement> | undefined` | — |  |
| `onContextMenuCapture` | `React.MouseEventHandler<HTMLDivElement> | undefined` | — |  |
| `onDoubleClick` | `React.MouseEventHandler<HTMLDivElement> | undefined` | — |  |
| `onDoubleClickCapture` | `React.MouseEventHandler<HTMLDivElement> | undefined` | — |  |
| `onFocus` | `((e: React.FocusEvent<Element>) => void) | undefined` | — | Handler that is called when the element receives focus. |
| `onFocusChange` | `((isFocused: boolean) => void) | undefined` | — | Handler that is called when the element's focus status changes. |
| `onGotPointerCapture` | `React.PointerEventHandler<HTMLDivElement> | undefined` | — |  |
| `onGotPointerCaptureCapture` | `React.PointerEventHandler<HTMLDivElement> | undefined` | — |  |
| `onHoverChange` | `((isHovering: boolean) => void) | undefined` | — | Handler that is called when the hover state changes. |
| `onHoverEnd` | `((e: HoverEvent) => void) | undefined` | — | Handler that is called when a hover interaction ends. |
| `onHoverStart` | `((e: HoverEvent) => void) | undefined` | — | Handler that is called when a hover interaction starts. |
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
| `onPress` | `((e: PressEvent) => void) | undefined` | — | Handler that is called when the press is released over the target. |
| `onPressChange` | `((isPressed: boolean) => void) | undefined` | — | Handler that is called when the press state changes. |
| `onPressEnd` | `((e: PressEvent) => void) | undefined` | — | Handler that is called when a press interaction ends, either over the target or when the pointer leaves the target. |
| `onPressStart` | `((e: PressEvent) => void) | undefined` | — | Handler that is called when a press interaction starts. |
| `onPressUp` | `((e: PressEvent) => void) | undefined` | — | Handler that is called when a press is released over the target, regardless of whether it started on the target or not. |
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
| `ping` | `string | undefined` | — | A space-separated list of URLs to ping when the link is followed. See [MDN](https://developer.mozilla.org/en-US/docs/Web/HTML/Element/a#ping). |
| `referrerPolicy` | `React.HTMLAttributeReferrerPolicy | undefined` | — | How much of the referrer to send when following the link. See [MDN](https://developer.mozilla.org/en-US/docs/Web/HTML/Element/a#referrerpolicy). |
| `rel` | `string | undefined` | — | The relationship between the linked resource and the current page. See [MDN](https://developer.mozilla.org/en-US/docs/Web/HTML/Attributes/rel). |
| `render` | `((props: React.DetailedHTMLProps<Required<Pick<React.AnchorHTMLAttributes<HTMLAnchorElement>, "href">> & Omit<React.AnchorHTMLAttributes<HTMLAnchorElement>, "href">, HTMLAnchorElement> | React.DetailedHTMLProps<React.HTMLAttributes<HTMLDivElement>, HTMLDivElement>, renderProps: WizardStepRenderProps) => React.ReactElement) | undefined` | — | Overrides the default DOM element with a custom render function. This allows rendering existing components with built-in styles and behaviors such as router links, animation libraries, and pre-styled components. Note: You can check if `'href' in props` in order to tell whether to render an `<a>` element. Requirements: - You must render the expected element type (e.g. if `<a>` is expected, you cannot render a   `<button>`). - Only a single root DOM element can be rendered (no fragments). - You must pass through props and ref to the underlying DOM element, merging with your own prop   as appropriate. |
| `routerOptions` | `undefined` | — | Options for the configured client side router. |
| `style` | `StyleOrFunction<WizardStepRenderProps> | undefined` | — | The inline [style](https://developer.mozilla.org/en-US/docs/Web/API/HTMLElement/style) for the element. A function may be provided to compute the style based on component state. |
| `suppressHydrationWarning` | `boolean | undefined` | — | A React-only flag that suppresses the warning React normally logs when an element's server-rendered content doesn't match the client render during hydration. See [React docs](https://react.dev/reference/react-dom/client/hydrateRoot#suppressing-unavoidable-hydration-mismatch-errors). |
| `target` | `React.HTMLAttributeAnchorTarget | undefined` | — | The target window for the link. See [MDN](https://developer.mozilla.org/en-US/docs/Web/HTML/Element/a#target). |
| `translate` | `"no" | "yes" | undefined` | — |  |

### WizardPanels

| Name | Type | Default | Description |
|------|------|---------|-------------|
| `children` | `((item: T) => ReactNode) | React.ReactNode` | — | The contents of the collection. |
| `className` | `string | undefined` | 'react-aria-WizardPanels' | The CSS [className](https://developer.mozilla.org/en-US/docs/Web/API/Element/className) for the element. |
| `dependencies` | `readonly any[] | undefined` | — | Values that should invalidate the item cache when using dynamic collections. |
| `dir` | `string | undefined` | — |  |
| `hidden` | `boolean | undefined` | — |  |
| `inert` | `boolean | undefined` | — |  |
| `items` | `Iterable<T> | undefined` | — | Item objects in the collection. |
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

### WizardPanel

| Name | Type | Default | Description |
|------|------|---------|-------------|
| `aria-describedby` | `string | undefined` | — | Identifies the element (or elements) that describes the object. |
| `aria-details` | `string | undefined` | — | Identifies the element (or elements) that provide a detailed, extended description for the object. |
| `aria-label` | `string | undefined` | — | Defines a string value that labels the current element. |
| `aria-labelledby` | `string | undefined` | — | Identifies the element (or elements) that labels the current element. |
| `children` | `ChildrenOrFunction<WizardPanelRenderProps>` | — | The children of the component. A function may be provided to alter the children based on component state. |
| `className` | `ClassNameOrFunction<WizardPanelRenderProps> | undefined` | 'react-aria-WizardPanel' | The CSS [className](https://developer.mozilla.org/en-US/docs/Web/API/Element/className) for the element. A function may be provided to compute the class based on component state. |
| `dir` | `string | undefined` | — |  |
| `hidden` | `boolean | undefined` | — |  |
| `id` | `Key | undefined` | — | The unique id of the corresponding step. |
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
| `render` | `DOMRenderFunction<"div", WizardPanelRenderProps> | undefined` | — | Overrides the default DOM element with a custom render function. This allows rendering existing components with built-in styles and behaviors such as router links, animation libraries, and pre-styled components. Requirements: - You must render the expected element type (e.g. if `<button>` is expected, you cannot render an   `<a>`). - Only a single root DOM element can be rendered (no fragments). - You must pass through props and ref to the underlying DOM element, merging with your own prop   as appropriate. |
| `shouldForceMount` | `boolean | undefined` | false | Whether to mount the wizard panel in the DOM even when it is not currently selected. Inactive panels are inert and cannot be interacted with. They must be styled appropriately so this is clear to the user visually. |
| `style` | `StyleOrFunction<WizardPanelRenderProps> | undefined` | — | The inline [style](https://developer.mozilla.org/en-US/docs/Web/API/HTMLElement/style) for the element. A function may be provided to compute the style based on component state. |
| `suppressHydrationWarning` | `boolean | undefined` | — | A React-only flag that suppresses the warning React normally logs when an element's server-rendered content doesn't match the client render during hydration. See [React docs](https://react.dev/reference/react-dom/client/hydrateRoot#suppressing-unavoidable-hydration-mismatch-errors). |
| `translate` | `"no" | "yes" | undefined` | — |  |
