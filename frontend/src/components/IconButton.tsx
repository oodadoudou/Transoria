import { forwardRef, type ButtonHTMLAttributes, type ReactNode } from 'react';
import styles from './IconButton.module.css';

interface IconButtonProps extends ButtonHTMLAttributes<HTMLButtonElement> {
  children: ReactNode;
  label: string;
  size?: 'md' | 'sm';
  tone?: 'default' | 'danger' | 'success';
  active?: boolean;
}

export const IconButton = forwardRef<HTMLButtonElement, IconButtonProps>(function IconButton(
  { children, label, size = 'md', tone = 'default', active = false, className, ...rest },
  ref,
) {
  const classes = [styles.btn, styles[size], styles[tone], active ? styles.active : '', className ?? '']
    .filter(Boolean)
    .join(' ');
  return (
    <button ref={ref} type="button" aria-label={label} title={label} className={classes} {...rest}>
      {children}
    </button>
  );
});
