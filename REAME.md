# Backlog:

Backlog is a cute little set of command line tools for job management. Users define jobs along with the resources required for each job. Then backlogd kicks off as many jobs as it can in parallel to fill your available hardware.

# Example:

Say I have a hundered audio files I want to generate transcripts from:

```bash
ls audio

1.wav 2.wav 3.wav ...
```

We can trnscribe a file with a command like:

```
whisper 1.wav --output_format txt
```

Of course we could loop over the files, but then we don't get any parallelism. To leverage backlog, first create a new job type.
Job types require a new job name, a definition of the resources required to run the job, and a script to kick off the job.

```
backlog job create transcribe type=cuda,ram=10000,compute=20 -- whisper @1 --output_format txt
```

The job name is `transcribe` the requirements are written in the [reserved](https://github.com/andrewguy9/reserved) requirements DSL and the script is just a series of command line arguments using `@1..@9` as arguments to the script.

The `backlog job create` has a few optional parameters.

```
backlog job create [--replace] [--priority=<priority>] <name> <requirements> -- <script>
```

Now we are ready to create tasks in for the backlog:

```bash
backlog task create <type> <args...>
```

For our tasks:

```bash
backlog task create transcribe audio/*.wav
```

To track our status:
```bash
backlog task status [--sucess|--failure|--pending] <type>
```

In our example:
```bash
backlog task status transcribe
1.wav success
2.wav failure
3.wav in_progress
4.wav in_progress
5.wav pending
...
100.wav pending
```

You can clear jobs from the database with `backlog task clear`.

```bash
backlog task clear [--sucess|--failure|--pending] <type>
```

In our example we can clear the succeeded tasks.

```bash
backlog task clear --success transcribe
1.wav
3.wav
4.wav
...
100.wav

backlog task list transcribe
2.wav failure

backlog task resubmit --failed transcribe
2.wav pending
```
