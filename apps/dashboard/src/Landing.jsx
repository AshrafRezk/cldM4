import { useEffect, useState } from "react";
import { Logo } from "./Logo.jsx";
import { haptic, prefersReducedMotion } from "./haptic.js";
import "./landing.css";

const CONTACT_URL = "https://www.cloudastick.com/";

const LINKS = [
  ["#what", "What it does"],
  ["#how", "How it works"],
  ["#data", "Your data"],
  ["#start", "Getting started"],
  ["#questions", "Questions"],
];

/** The sample call. `fills` names the record field an answer completes. */
const CALLS = {
  en: {
    button: "English",
    dir: "ltr",
    turns: [
      { who: "ai", text: "Hello, this is customer support. What is your name?" },
      { who: "caller", text: "Mona Adel", fills: "name" },
      { who: "ai", text: "Thank you. What number can we reach you on?" },
      { who: "caller", text: "0100 555 0123" },
      { who: "ai", text: "I heard 01005550123. Is that right?" },
      { who: "caller", text: "Yes, that's right.", fills: "phone" },
      { who: "ai", text: "What can we help you with?" },
      { who: "caller", text: "My order arrived broken.", fills: "issue" },
    ],
    record: { name: "Mona Adel", phone: "01005550123", issue: "My order arrived broken." },
  },
  ar: {
    button: "العربية",
    dir: "rtl",
    turns: [
      { who: "ai", text: "أهلاً بيك، معاك خدمة العملاء. ممكن الاسم؟" },
      { who: "caller", text: "منى عادل", fills: "name" },
      { who: "ai", text: "شكراً. إيه رقم الموبايل اللي نكلمك عليه؟" },
      { who: "caller", text: "٠١٠٠ ٥٥٥ ٠١٢٣" },
      { who: "ai", text: "الرقم 01005550123، صح كده؟" },
      { who: "caller", text: "أيوه، صح.", fills: "phone" },
      { who: "ai", text: "نقدر نساعدك في إيه؟" },
      { who: "caller", text: "الأوردر وصل مكسور.", fills: "issue" },
    ],
    record: { name: "منى عادل", phone: "01005550123", issue: "الأوردر وصل مكسور." },
  },
};

const FIELDS = [
  ["name", "Contact name"],
  ["phone", "Phone"],
  ["issue", "What happened"],
];

const JOBS = [
  {
    title: "Takes calls",
    body: "Your customer opens a link and talks, with no app to install. Cloudiator asks the questions you wrote and listens to the answers.",
    before: "Someone answers, takes notes, then types them in",
    after: "The answers arrive as a record, ready to check",
    uses: "Support cases, patient programs, new customer sign-up",
  },
  {
    title: "Reads documents",
    body: "Send a photo or a PDF and get the text back, so nobody has to retype it.",
    before: "Someone reads the invoice and copies it out",
    after: "The text is there to search, check and use",
    uses: "Invoices, forms, letters, scanned pages",
  },
  {
    title: "Answers your team",
    body: "Staff ask in everyday Arabic or English, from Salesforce or your own tools. It can draft a reply, sum up a long text, or turn a table into a chart.",
    before: "Someone digs through text and spreadsheets",
    after: "A first draft or a chart, ready to review",
    uses: "Draft replies, summaries, quick reports",
  },
];

const FLOW = [
  { who: "You", title: "Write your questions", body: "In Salesforce, in your own words. Choose which field each answer fills." },
  { who: "Your customer", title: "Opens a link and talks", body: "They pick Arabic or English and answer out loud, one question at a time." },
  { who: "Cloudiator", title: "Listens and checks", body: "It turns speech into text and reads numbers back, so a wrong digit can be corrected." },
  { who: "Your team", title: "Picks up the record", body: "The answers go into Salesforce with the written conversation, for a person to act on." },
];

const DATA = [
  { what: "What callers say", where: "Turned into text on our own computer. It is not sent to a public AI service." },
  { what: "The finished record", where: "Goes into your Salesforce, in the fields you chose." },
  { what: "What your team sends it", where: "Leaves your Salesforce and is handled on our computer, using only the features you switched on." },
  { what: "Access keys and usage counts", where: "Kept in a cloud database. Keys are stored scrambled, so they can't be read back." },
  { what: "Address and web lookups", where: "Send your search words to public services such as OpenStreetMap, only if you use those features." },
];

const START = [
  { title: "Pick one job", body: "Start small: one type of call or one kind of document." },
  { title: "We set up your access", body: "You get your own key, with only the features you need switched on." },
  { title: "Connect Salesforce", body: "Your Salesforce administrator installs the app and pastes in the key." },
  { title: "Try it, then share it", body: "Your team makes test calls first. When you are happy, send customers the link." },
];

const GOOD = [
  "You ask callers the same questions every time",
  "Your customers speak Egyptian Arabic, English, or a mix",
  "Your team already works in Salesforce",
  "You'd rather not send conversations to a public AI service",
];

const NOT_YET = [
  "Many people calling at the same moment",
  "Open-ended sales or complaint conversations",
  "Medical, legal or financial decisions without a person",
  "Making or editing video",
];

const QUESTIONS = [
  ["Is this the same as ChatGPT?", "No. ChatGPT is a general assistant that knows a little about everything. Cloudiator does a few office jobs, follows the questions you write, and runs on a computer we operate. For open-ended writing or research, ChatGPT will usually do better."],
  ["What if it mishears someone?", "It reads numbers back and asks the caller to confirm them. The written conversation is kept with the record, so your team can check anything that looks wrong. Like any speech system, it does make mistakes, so a person should review important details."],
  ["What if a caller asks a question of their own?", "You can prepare answers to common questions. Cloudiator chooses from the answers you wrote and doesn't make up its own during a call."],
  ["How many people can call at once?", "One at a time today. Everyone else waits in line, hears a hold message, and sees their place. Tell us your busiest hour and we'll say honestly whether it fits."],
  ["Do my customers need an app or an account?", "No. They open a link in their browser, allow the microphone, and start talking."],
  ["What happens if Cloudiator is offline?", "New calls and AI answers pause until it's back. Records already in your Salesforce are not affected."],
];

function DemoCall() {
  const [lang, setLang] = useState("en");
  // Complete on arrival; replaying is optional, so nobody has to wait to read it.
  const [shown, setShown] = useState(CALLS.en.turns.length);
  const call = CALLS[lang];
  const total = call.turns.length;
  const playing = shown < total;

  useEffect(() => {
    if (!playing) return undefined;
    const timer = window.setTimeout(() => setShown((n) => n + 1), call.turns[shown].who === "ai" ? 1100 : 850);
    return () => window.clearTimeout(timer);
  }, [playing, shown, call]);

  const filled = new Set(call.turns.slice(0, shown).map((turn) => turn.fills).filter(Boolean));

  const choose = (next) => {
    haptic("select");
    setLang(next);
    setShown(CALLS[next].turns.length);
  };

  return (
    <figure className="lp-demo" aria-label="Example call and the Salesforce record it creates">
      <div className="lp-demo-bar">
        <div className="lp-switch" role="group" aria-label="Language of the example">
          {Object.entries(CALLS).map(([key, item]) => (
            <button key={key} type="button" lang={key} aria-pressed={lang === key} onClick={() => choose(key)}>
              {item.button}
            </button>
          ))}
        </div>
        {prefersReducedMotion() ? null : (
          <button
            type="button"
            className="lp-replay"
            disabled={playing}
            onClick={() => {
              haptic("tap");
              setShown(1);
            }}
          >
            {playing ? "Playing…" : "Play the call"}
          </button>
        )}
      </div>
      <div className="lp-demo-body">
        <div className="lp-call">
          <p className="lp-demo-title">The call</p>
          <ol aria-label="Conversation" lang={lang} dir={call.dir}>
            {call.turns.map((turn, index) => (
              <li key={`${lang}-${index}`} className={`${turn.who}${index < shown ? "" : " later"}`}>
                <span className="lp-sr">{turn.who === "ai" ? "Cloudiator: " : "Caller: "}</span>
                {turn.text}
              </li>
            ))}
          </ol>
        </div>
        <div className="lp-record">
          <p className="lp-demo-title">The record in Salesforce</p>
          <dl>
            {FIELDS.map(([key, label]) => (
              <div key={key} className={filled.has(key) ? "on" : ""}>
                <dt>{label}</dt>
                <dd dir="auto">{filled.has(key) ? call.record[key] : "Waiting for the answer"}</dd>
              </div>
            ))}
          </dl>
          <p className="lp-record-foot">{filled.size === FIELDS.length ? "Ready for your team" : `${filled.size} of ${FIELDS.length} answers`}</p>
        </div>
      </div>
      <figcaption>An example with made-up details.</figcaption>
    </figure>
  );
}

function ContactLink({ children, className = "lp-btn" }) {
  return (
    <a className={className} href={CONTACT_URL} target="_blank" rel="noreferrer" onClick={() => haptic("tap")}>
      {children}
    </a>
  );
}

export function Landing({ go }) {
  useEffect(() => {
    document.documentElement.classList.add("on-landing");
    return () => document.documentElement.classList.remove("on-landing");
  }, []);

  return (
    <div className="lp">
      <a className="lp-skip" href="#main">Skip to content</a>
      <header className="lp-nav">
        <button type="button" className="lp-brand" onClick={() => go("/")} aria-label="Cloudiator, home">
          <Logo withWord size={32} animated={false} />
        </button>
        <nav aria-label="On this page">
          {LINKS.map(([href, label]) => (
            <a key={href} href={href}>{label}</a>
          ))}
        </nav>
        <ContactLink className="lp-top-cta">Talk to us</ContactLink>
      </header>

      <main id="main">
        <section className="lp-hero">
          <div className="lp-hero-text">
            <h1>Private AI that takes calls and fills in Salesforce</h1>
            <p>
              Cloudiator talks with your customers in Arabic or English, asks the questions you wrote, and turns the
              answers into Salesforce records. Your team checks them instead of typing them.
            </p>
            <div className="lp-actions">
              <ContactLink>Talk to us</ContactLink>
              <a className="lp-btn quiet" href="#how">See how it works</a>
            </div>
          </div>
          <DemoCall />
        </section>

        <section id="what" className="lp-band">
          <h2>Three jobs it can take off your team</h2>
          <div className="lp-jobs">
            {JOBS.map((job) => (
              <article key={job.title}>
                <h3>{job.title}</h3>
                <p>{job.body}</p>
                <dl>
                  <div><dt>Today</dt><dd>{job.before}</dd></div>
                  <div className="after"><dt>With Cloudiator</dt><dd>{job.after}</dd></div>
                </dl>
                <p className="lp-uses"><b>Good for:</b> {job.uses}</p>
              </article>
            ))}
          </div>
        </section>

        <section id="how" className="lp-band mint">
          <h2>How a call becomes a record</h2>
          <ol className="lp-flow">
            {FLOW.map((step) => (
              <li key={step.title}>
                <span className="lp-who">{step.who}</span>
                <h3>{step.title}</h3>
                <p>{step.body}</p>
              </li>
            ))}
          </ol>
        </section>

        <section id="data" className="lp-band deep">
          <div className="lp-split">
            <div>
              <h2>Where your information goes</h2>
              <p>
                The AI runs on a computer we operate, instead of a public AI service. Here is what happens to each kind
                of information, including the parts that do leave that computer.
              </p>
            </div>
            <dl className="lp-data">
              {DATA.map((row) => (
                <div key={row.what}><dt>{row.what}</dt><dd>{row.where}</dd></div>
              ))}
            </dl>
          </div>
        </section>

        <section className="lp-band">
          <h2>Is it right for you?</h2>
          <div className="lp-fit">
            <div className="yes">
              <h3>A good fit if</h3>
              <ul>{GOOD.map((item) => <li key={item}>{item}</li>)}</ul>
            </div>
            <div className="no">
              <h3>Not the right tool yet for</h3>
              <ul>{NOT_YET.map((item) => <li key={item}>{item}</li>)}</ul>
            </div>
          </div>
        </section>

        <section id="start" className="lp-band mint">
          <h2>Getting started</h2>
          <ol className="lp-start">
            {START.map((step) => (
              <li key={step.title}><h3>{step.title}</h3><p>{step.body}</p></li>
            ))}
          </ol>
        </section>

        <section id="questions" className="lp-band">
          <div className="lp-split">
            <h2>Questions people ask</h2>
            <div className="lp-faq">
              {QUESTIONS.map(([question, answer], index) => (
                <details key={question} open={index === 0}>
                  <summary>{question}</summary>
                  <p>{answer}</p>
                </details>
              ))}
              <details className="tech">
                <summary>Details for your technical team</summary>
                <ul>
                  <li>OpenAI-compatible API at <code>api.cloudiator.org</code>, with a separate key for each customer.</li>
                  <li>Connects to Salesforce and Agentforce with Named Credentials and External Services (OpenAPI 3.0.3).</li>
                  <li>Chat runs on Gemma 4 on a dedicated Mac. Requests are handled one at a time.</li>
                  <li>Admin sign-in goes through Cloudflare Access, with no shared password.</li>
                  <li><a href="https://api.cloudiator.org/v1/health" target="_blank" rel="noreferrer">Current service status</a></li>
                </ul>
              </details>
            </div>
          </div>
        </section>

        <section className="lp-close">
          <h2>Tell us about one call your team repeats every day</h2>
          <p>We'll tell you whether Cloudiator can take it, and what it would need.</p>
          <ContactLink>Talk to us</ContactLink>
        </section>
      </main>

      <footer className="lp-foot">
        <Logo withWord size={26} animated={false} />
        <p>Cloudiator is made by <ContactLink className="">Cloudastick</ContactLink></p>
        <button type="button" onClick={() => go("/console")}>Admin sign in</button>
      </footer>
    </div>
  );
}
