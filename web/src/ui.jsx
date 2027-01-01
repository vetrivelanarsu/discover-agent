import React from 'react';

export function Icon({name, size = 18, ...props}) {
  const paths = {
    check: <path d="m5 12 4 4L19 6" />,
    close: <path d="m6 6 12 12M18 6 6 18" />,
    arrow: <path d="M5 12h14m-5-5 5 5-5 5" />,
    chevron: <path d="m9 5 7 7-7 7" />,
    refresh: <><path d="M20 7v5h-5M4 17v-5h5" /><path d="M6.1 7A7 7 0 0 1 18 6l2 6M4 12l2 6a7 7 0 0 0 11.9-1" /></>,
    trace: <><path d="M7 5v14m10-14v6a4 4 0 0 1-4 4H7" /><circle cx="7" cy="4" r="2" /><circle cx="17" cy="4" r="2" /><circle cx="7" cy="20" r="2" /></>,
    article: <><path d="M5 3h14v18H5zM9 7h6M9 11h6M9 15h4" /></>,
    link: <><path d="m10 13 4-4m-6 6-1 1a4 4 0 0 1-6-6l4-4a4 4 0 0 1 6 0m2 2 1-1a4 4 0 0 1 6 6l-4 4a4 4 0 0 1-6 0" transform="translate(1 1)" /></>,
    clock: <><circle cx="12" cy="12" r="8" /><path d="M12 7v5l3 2" /></>,
    info: <><circle cx="12" cy="12" r="9" /><path d="M12 11v6m0-10v1" /></>,
  };
  return <svg width={size} height={size} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true" {...props}>{paths[name] || paths.info}</svg>;
}

export function Badge({status, children}) {
  return <span className={`badge badge-${status}`}><span className="status-dot" />{children || status}</span>;
}

export function EmptyState({title, children, action}) {
  return <div className="empty-state"><div className="empty-symbol"><Icon name="article" size={26} /></div><h3>{title}</h3><p>{children}</p>{action}</div>;
}
