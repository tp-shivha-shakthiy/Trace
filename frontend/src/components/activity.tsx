import { Fragment } from "react";
import { Link } from "react-router-dom";
import { repositoryRoute, type ActivityRecord } from "../lib/derive";
import { dayKey, eventTypeLabel, formatDay, formatTime } from "../lib/format";
import { developerRoute, useSession } from "../lib/session";
import { eventIcon, Icon } from "./Icon";

/** Chronological event timeline grouped by local day. */
export function ActivityTimeline({
  records,
  showDeveloper = true,
  linkRepositories = true,
}: {
  records: ActivityRecord[];
  showDeveloper?: boolean;
  linkRepositories?: boolean;
}) {
  const { me } = useSession();
  let currentDay = "";
  return (
    <ol className="timeline">
      {records.map(({ event, developer }, i) => {
        const day = dayKey(event.occurred_at);
        const header = day !== currentDay;
        currentDay = day;
        return (
          <Fragment key={`${developer.username}-${event.occurred_at}-${i}`}>
            {header && (
              <li className="timeline-day" aria-hidden="false">
                {formatDay(event.occurred_at)}
              </li>
            )}
            <li className="timeline-item">
              <span className="timeline-marker">
                <Icon name={eventIcon(event.event_type)} />
              </span>
              <div className="timeline-main">
                <div className="row row-wrap" style={{ gap: 6 }}>
                  <span style={{ fontWeight: 500 }}>{eventTypeLabel(event.event_type)}</span>
                  {event.repository ? (
                    linkRepositories ? (
                      <Link to={repositoryRoute(event.repository)} className="mono">
                        {event.repository}
                      </Link>
                    ) : (
                      <span className="mono muted">{event.repository}</span>
                    )
                  ) : (
                    <span className="subtle">no repository</span>
                  )}
                </div>
                <div className="timeline-meta">
                  {showDeveloper && (
                    <Link to={developerRoute(developer.username, me)} className="muted">
                      @{developer.username}
                    </Link>
                  )}
                  {event.resource_id && (
                    <span className="mono" title="Resource identifier recorded for this event">
                      {event.resource_id}
                    </span>
                  )}
                </div>
              </div>
              <time className="timeline-time" dateTime={event.occurred_at} title={new Date(event.occurred_at).toLocaleString()}>
                {formatTime(event.occurred_at)}
              </time>
            </li>
          </Fragment>
        );
      })}
    </ol>
  );
}
