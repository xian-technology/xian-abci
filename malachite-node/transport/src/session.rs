//! Wake pending I/O on both halves of a connection when its pin is revoked.
use std::{
    io,
    pin::Pin,
    task::{Context, Poll},
};

use futures::{AsyncRead, AsyncWrite};
use futures_rustls::TlsStream;
use tokio_util::sync::{CancellationToken, WaitForCancellationFutureOwned};

type Waiter = Pin<Box<WaitForCancellationFutureOwned>>;

pub struct Session<T> {
    tls: TlsStream<T>,
    revoked: CancellationToken,
    read: Waiter,
    write: Waiter,
}

impl<T> Session<T> {
    pub(crate) fn new(tls: TlsStream<T>, revoked: CancellationToken) -> Self {
        Self {
            tls,
            read: Box::pin(revoked.clone().cancelled_owned()),
            write: Box::pin(revoked.clone().cancelled_owned()),
            revoked,
        }
    }

    pub fn session(&self) -> &rustls::CommonState {
        self.tls.get_ref().1
    }

    fn check(&mut self, cx: &mut Context<'_>, reading: bool) -> io::Result<()> {
        let waiter = if reading {
            &mut self.read
        } else {
            &mut self.write
        };
        if self.revoked.is_cancelled() || waiter.as_mut().poll(cx).is_ready() {
            return Err(io::Error::new(
                io::ErrorKind::PermissionDenied,
                "peer key revoked",
            ));
        }
        Ok(())
    }
}

impl<T: AsyncRead + AsyncWrite + Unpin> AsyncRead for Session<T> {
    fn poll_read(
        mut self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        dst: &mut [u8],
    ) -> Poll<io::Result<usize>> {
        self.check(cx, true)?;
        Pin::new(&mut self.tls).poll_read(cx, dst)
    }
}

impl<T: AsyncRead + AsyncWrite + Unpin> AsyncWrite for Session<T> {
    fn poll_write(
        mut self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        src: &[u8],
    ) -> Poll<io::Result<usize>> {
        self.check(cx, false)?;
        Pin::new(&mut self.tls).poll_write(cx, src)
    }

    fn poll_flush(mut self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<io::Result<()>> {
        self.check(cx, false)?;
        Pin::new(&mut self.tls).poll_flush(cx)
    }

    fn poll_close(mut self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<io::Result<()>> {
        self.check(cx, false)?;
        Pin::new(&mut self.tls).poll_close(cx)
    }
}
